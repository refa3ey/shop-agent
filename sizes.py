"""Sizes of each product. The owner knows how his clothes fit, so the bot asks him and remembers it."""
import re
import threading
import time
from itertools import takewhile

from database import connect
from tools import search_products, similar, words

TABLES = """
CREATE TABLE IF NOT EXISTS fits (
    product TEXT PRIMARY KEY,                         -- name_en in items
    fit     TEXT NOT NULL                             -- box fit, baggy, high waist...
);
CREATE TABLE IF NOT EXISTS size_chart (
    product    TEXT NOT NULL,
    size       TEXT NOT NULL,
    place      INTEGER NOT NULL,                      -- 0 = the smallest size
    min_height REAL NOT NULL, max_height REAL NOT NULL,   -- cm
    min_weight REAL, max_weight REAL,                 -- kg, empty if the owner says it is not important
    PRIMARY KEY (product, size)
);
"""
LETTERS = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "XXXL", "3XL", "4XL", "5XL"]
NO_SIZES = ("one size", "free size", "onesize")
SIZE_WORDS = {"s": "small|سمول|صغير", "m": "medium|ميديم|ميديام|متوسط", "l": "large|لارج|كبير", "x": "extra|اكس|إكس"}
CHECK_EVERY = 10  # seconds between two looks for new products
EXAMPLE = "\u200e166-175 55-65\u200e"  # \u200e keeps the numbers in this order inside Arabic text


def prepare(db):
    db.executescript(TABLES)


# ---------- The charts ----------

def size_place(size):
    """For sorting: 30, 32, 34 and S, M, L, XL."""
    if size.isdigit():
        return 0, int(size)
    return (1, LETTERS.index(size.upper())) if size.upper() in LETTERS else (2, 0)


def product_sizes(db, product):
    """The sizes the shop sells of one product, from small to big."""
    rows = db.execute("SELECT DISTINCT size FROM items WHERE name_en = ?", (product,))
    return sorted((row["size"] for row in rows if row["size"].lower() not in NO_SIZES), key=size_place)


def get_chart(db, product):
    return db.execute("SELECT * FROM size_chart WHERE product = ? ORDER BY place", (product,)).fetchall()


def save_chart(db, product, fit, ranges):
    """ranges = {size: (min_height, max_height, min_weight, max_weight)}, from small to big."""
    with db:  # all sizes are saved together, or none of them
        db.execute("INSERT OR REPLACE INTO fits VALUES (?, ?)", (product, fit))
        db.execute("DELETE FROM size_chart WHERE product = ?", (product,))
        for place, (size, numbers) in enumerate(ranges.items()):
            db.execute("INSERT INTO size_chart VALUES (?, ?, ?, ?, ?, ?, ?)", (product, size, place, *numbers))


def products_to_ask(db):
    """Products with sizes that the owner did not explain yet. A new size counts too."""
    products = [row["name_en"] for row in db.execute("SELECT DISTINCT name_en FROM items ORDER BY name_en")]
    return [product for product in products
            if set(product_sizes(db, product)) - {row["size"] for row in get_chart(db, product)}]


def add_fit(db, options):
    """Put the owner's words about the fit into the search results."""
    fits = {row["product"]: row["fit"] for row in db.execute("SELECT * FROM fits")}
    return [{**option, "fit": fits[option["name"]]} if option["name"] in fits else option for option in options]


def suggest_size(db, product, height_cm, weight_kg=None):
    """Choose a size from the owner's chart, so the AI does not guess."""
    names = sorted({option["name"]: option["name_ar"] for option in search_products(db, product)}.items())
    if len(names) > 1:  # "box fit jacket" also finds the other jackets, so all his words must match
        names = [(en, ar) for en, ar in names
                 if all(any(similar(w, n) for n in words(en) + words(ar)) for w in words(product))] or names
    if not product or len(names) != 1:
        return {"error": f"Ask which product he means: {', '.join(en for en, ar in names) or 'search for it first'}"}
    name = names[0][0]
    if not product_sizes(db, name):
        return {"product": name, "size": "one size", "note": "This product has only one size."}
    chart = get_chart(db, name)
    if not chart:
        return {"error": "The owner did not give the sizes of this product yet. Do not guess, use call_owner."}

    height, weight = float(height_cm), float(weight_kg or 0)
    if height < 3:  # he wrote 1.78
        height *= 100
    if chart[0]["max_weight"] and not weight:
        return {"error": "This product also needs his weight in kg. Ask for it."}
    if not 40 <= height <= 230 or weight and not 2 <= weight <= 250:
        return {"error": "These numbers look wrong. Ask again for the height in cm and the weight in kg."}

    last = len(chart) - 1
    by_height = next((i for i, row in enumerate(chart) if height <= row["max_height"]), last + 1)
    by_weight = 0
    if chart[0]["max_weight"]:
        by_weight = next((i for i, row in enumerate(chart) if weight <= row["max_weight"]), last + 1)
    place = max(by_height, by_weight)
    row = chart[min(place, last)]

    result = {"product": name, "size": row["size"],
              "note": "Say this is the usual size from the shop's own guide, not a promise."}
    if place > last:
        result = {"product": name, "biggest_size": row["size"],
                  "note": f"He is above our biggest size, {row['size']}. Tell him once that it will be small on him, and "
                          "do not advise it. If he still wants it, that is his choice, so take the order."}
    elif abs(by_height - by_weight) > 1:
        result["note"] += (f" His height fits {chart[by_height]['size']} and his weight fits "
                           f"{chart[by_weight]['size']}, so tell him it can be loose or long.")
    if height < chart[0]["min_height"] - 3:
        result["note"] += " He is shorter than our smallest size is made for, so say it can be big on him."
    result["in_stock"] = [f"{item['color_en']}, {item['price']} EGP" for item in db.execute(
        "SELECT * FROM items WHERE name_en = ? AND size = ? AND stock > 0", (name, row["size"]))]
    if not result["in_stock"]:
        result["note"] += " This size is sold out now, so say it, and do not push another size."
    return result


# ---------- Asking the owner ----------

def read_line(text, sizes):
    """'M: 166-175 55-65' or '166-175 55-65 for medium' -> ('M', (166, 175, 55, 65)).

    The size is None if he did not write it. The numbers are None if we cannot read them.
    """
    text = text.lower().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    text = re.sub(r"^\W*\d[.)]\s+", "", text)  # "1. " from a list
    text = re.sub(r"(?<=\.\d\d)\s*m\b", "", text)  # "1.75 m" is a height, not size M
    for letter, names in SIZE_WORDS.items():
        text = re.sub(names, letter, text)
    text = re.sub(r"(?<=x)[\s-]+(?=[xsl]\b)", "", text)  # "x large" -> "xl"

    size, found = None, re.search(r"\b\d?x*[sml]\b", text)
    if found:
        size = found[0].upper().replace("2X", "XX").replace("3X", "XXX")
        size = next((s for s in sizes if s.upper().replace("2X", "XX").replace("3X", "XXX") == size), size)
        text = text.replace(found[0], " ", 1)
    numbers = re.findall(r"\d+(?:\.\d+)?", text)
    if len(numbers) in (3, 5) and not size and sizes[0].isdigit():  # jeans: "32: 165-182 64-74"
        size = numbers.pop(-1 if numbers[-1] in sizes else 0)
    return size, check_ranges([float(n) for n in numbers])


def check_ranges(numbers):
    """(min_height, max_height, min_weight, max_weight), or None if the numbers make no sense."""
    if len(numbers) not in (2, 4):
        return None
    numbers[:2] = [n * 100 if n < 3 else n for n in numbers[:2]]  # 1.66 -> 166
    low, high = numbers[:2]
    if not 40 <= low < high <= 230:
        return None
    if len(numbers) == 2:
        return low, high, None, None
    return tuple(numbers) if 2 <= numbers[2] < numbers[3] <= 250 else None


class SizeHelper:
    """Asks the owner about a product, one size at a time."""

    def __init__(self, telegram, owner_id):
        self.telegram = telegram
        self.id = owner_id
        self.now = None  # the product we are asking about
        self.asked = set()  # new products we already told him about
        db = connect()
        prepare(db)
        db.close()
        threading.Thread(target=self.watch, daemon=True).start()

    def say(self, text, buttons=()):
        return self.telegram.send(self.id, text, buttons)

    def watch(self):
        """Look for new products all the time, and ask the owner about them."""
        started = False
        while True:
            try:
                db = connect()
                new = [product for product in products_to_ask(db) if product not in self.asked]
                text = "🆕 منتج جديد في المحل! محتاج مقاساته عشان أعرف أنصح العملاء:" if started else (
                    "📏 المنتجات دي محتاجة مقاسات، عشان أعرف أنصح العملاء. اختار منتج:")
                if not new or self.say(text, self.buttons(db, new)):  # if Telegram fails, we try again
                    self.asked.update(new)
                    started = True
                db.close()
            except Exception as problem:  # one problem must not stop this forever
                print(f"Problem while looking for new products: {problem}")
            time.sleep(CHECK_EVERY)

    def buttons(self, db, products):
        waiting = products_to_ask(db)
        rows = []
        for product in products:
            row = db.execute("SELECT MIN(rowid) AS number, name_ar FROM items WHERE name_en = ?", (product,)).fetchone()
            rows.append([(("❗ " if product in waiting else "✅ ") + row["name_ar"], f"sizes:{row['number']}")])
        return rows

    def menu(self, db):
        """/sizes: every product that has sizes."""
        names = [row["name_en"] for row in db.execute("SELECT DISTINCT name_en FROM items ORDER BY name_en")]
        self.say("اختار منتج عشان تكتب مقاساته أو تغيرها.\n✅ عندي مقاساته   ❗ لسه محتاجها",
                 self.buttons(db, [name for name in names if product_sizes(db, name)]))

    def start(self, number):
        db = connect()
        item = db.execute("SELECT * FROM items WHERE rowid = ?", (number,)).fetchone()
        self.now = {"product": item["name_en"], "name": item["name_ar"], "number": number, "fit": "",
                    "sizes": product_sizes(db, item["name_en"]), "ranges": {}}
        db.close()
        self.say(f"📏 {item['name_ar']}\n\nقصته إيه؟ اكتبها بكلامك، مثلا: عادي، بوكس فيت، باجي، هاي ويست، طويل.",
                 [[("إلغاء", "sizes_cancel:0")]])

    def answer(self, text):
        """The owner wrote something while we ask him about a product. Each line is one size."""
        now = self.now
        lines = [line for line in text.splitlines() if line.strip()]
        if not now["fit"]:
            if any(read_line(line, now["sizes"])[1] for line in lines):
                self.say("الأرقام جاية كمان شوية 🙂 الأول قصته إيه؟ مثلا: عادي، بوكس فيت، باجي.")
                return
            now["fit"] = text[:100]
            self.ask_next()
            return
        left, extra = self.sizes_left(), []
        read = [read_line(line, now["sizes"]) for line in lines]
        if left and all(size for size, ranges in read):  # he wrote the size on every line, so we use it
            extra = [size for size, ranges in read if size not in now["sizes"]]
            read = dict(read)
            if left[0] not in read:
                self.problem(f"محتاج مقاس {left[0]} دلوقتي. المقاسات اللي في المحل: {'، '.join(now['sizes'])}.")
                return
            rows = [(size, read[size]) for size in takewhile(lambda size: size in read, left)]
        elif left and len(read) > len(left):
            self.problem(f"بعت {len(read)} سطور، وأنا محتاج {len(left)} بس: {'، '.join(left)}.\n"
                         f"اكتب اسم المقاس جنب الأرقام وأنا هاخد اللي محتاجه، كده:\n\u200e{left[0]} 166-175 55-65\u200e")
            return
        else:
            rows = list(zip(left, [ranges for size, ranges in read]))
        for size, ranges in rows:
            wrong = self.what_is_wrong(ranges, list(now["ranges"].values()))
            if wrong:
                self.problem(f"مقاس {size}: {wrong}")
                return
            now["ranges"][size] = ranges
        self.ask_next(f"ماحفظتش {'، '.join(extra)}، لأن المنتج ده مش متوفر بيهم في المحل.\n\n" if extra else "")

    def sizes_left(self):
        return self.now["sizes"][len(self.now["ranges"]):]

    def what_is_wrong(self, ranges, before):
        """Check the numbers of one size against the smaller size before it."""
        if ranges is None:
            return f"مش فاهم الأرقام. اكتب الطول من كام لكام، وبعده الوزن:\n{EXAMPLE}"
        if not before:
            return ""
        height, weight = ranges[1], ranges[3]
        if weight and not before[-1][3]:
            return "كتبت الوزن هنا، بس المقاس اللي قبله من غير وزن. اكتب الطول بس، أو ابدأ من الأول واكتب الوزن لكل المقاسات."
        if before[-1][3] and not weight:
            return "محتاج الوزن كمان، زي المقاس اللي قبله."
        if height < before[-1][1] or (weight or 0) < (before[-1][3] or 0):
            return "الأرقام دي أصغر من المقاس اللي قبله. راجعها واكتبها تاني."
        return ""

    def problem(self, text):
        self.say(text, [[("✏️ من الأول", f"sizes:{self.now['number']}"), ("إلغاء", "sizes_cancel:0")]])

    def ask_next(self, note=""):
        now, left = self.now, self.sizes_left()
        if left:
            text = f"📏 {now['name']}، مقاس {left[0]}: بيناسب طول كام ووزن كام؟"
            if not now["ranges"]:
                text += (f"\nالمقاسات اللي في المحل: {'، '.join(left)}"
                         f"\n\nاكتب الطول وبعده الوزن، كده:\n{EXAMPLE}\nلو الوزن مش مهم، اكتب الطول بس.")
                if len(left) > 1:
                    text += "\n\nممكن كمان تكتبهم كلهم في رسالة واحدة، كل مقاس في سطر."
            self.say(note + text)
            return
        lines = [f"📏 {now['name']} ({now['fit']})"]
        for size, (low, high, light, heavy) in now["ranges"].items():
            lines.append(f"\u200f• {size}: طول من {low:g} لـ {high:g}" + (f"، وزن من {light:g} لـ {heavy:g}" if heavy else ""))
        self.say(note + "\n".join(lines) + "\n\nكده صح؟",
                 [[("✅ احفظ", "sizes_save:0"), ("✏️ من الأول", f"sizes:{now['number']}")]])

    def press(self, action, number):
        """A button about sizes. Returns the small note Telegram shows."""
        if action == "sizes":
            self.start(number)
            return ""
        now, self.now = self.now, None
        if action == "sizes_cancel" or not now or len(now["ranges"]) < len(now["sizes"]):
            return "اتلغى"
        db = connect()
        save_chart(db, now["product"], now["fit"], now["ranges"])
        self.asked.discard(now["product"])  # so we ask again if he adds a new size later
        waiting = products_to_ask(db)
        self.say(f"✅ حفظت مقاسات {now['name']}. من دلوقتي هنصح العملاء بيها."
                 + ("\n\nالمنتجات دي لسه محتاجة مقاسات:" if waiting else ""), self.buttons(db, waiting))
        db.close()
        return "اتحفظ"