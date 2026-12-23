import re
import sqlite3
from difflib import SequenceMatcher

from database import connect

# Delivery prices in EGP. Each client gives us their own.
NEAR, MEDIUM, FAR = 60, 75, 95
SHIPPING = {
    "Cairo": NEAR, "Giza": NEAR, "Qalyubia": NEAR,
    "Alexandria": MEDIUM, "Beheira": MEDIUM, "Gharbia": MEDIUM, "Monufia": MEDIUM,
    "Dakahlia": MEDIUM, "Kafr El Sheikh": MEDIUM, "Damietta": MEDIUM, "Sharqia": MEDIUM,
    "Port Said": MEDIUM, "Ismailia": MEDIUM, "Suez": MEDIUM, "Faiyum": MEDIUM,
    "Beni Suef": FAR, "Minya": FAR, "Asyut": FAR, "Sohag": FAR, "Qena": FAR,
    "Luxor": FAR, "Aswan": FAR, "Red Sea": FAR, "New Valley": FAR, "Matrouh": FAR,
    "North Sinai": FAR, "South Sinai": FAR,
}
MAX_QUANTITY = 10  # a bigger order goes to the owner


def words(text):
    """Split text into simple words, so أسود = اسود and T-Shirt = tshirt."""
    text = text.lower().replace("-", "")
    text = re.sub("[أإآ]", "ا", text).replace("ة", "ه").replace("ى", "ي")
    return [re.sub("^ال", "", word) for word in re.findall(r"\w+", text)]


def similar(a, b):
    """True for the same word, even with a small spelling mistake."""
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.7


def search_products(db, product="", color="", size=""):
    """Find items. Leave a field empty to see everything."""
    found = []
    for item in db.execute("SELECT * FROM items ORDER BY name_en, color_en, size"):
        names = words(item["name_en"]) + words(item["name_ar"])
        colors = words(item["color_en"]) + words(item["color_ar"])
        if product and not any(similar(w, n) for w in words(product) for n in names):
            continue
        if color and not any(similar(w, c) for w in words(color) for c in colors):
            continue
        if size and size.strip().lower() != item["size"].lower():
            continue
        found.append({
            "sku": item["sku"], "name": item["name_en"], "name_ar": item["name_ar"],
            "color": item["color_en"], "size": item["size"], "price": item["price"],
            "in_stock": item["stock"] > 0, "left": item["stock"],
        })
    return found


def quote_order(db, items, governorate):
    """Check the stock and calculate the total. items = [{"sku": ..., "quantity": ...}]"""
    if governorate not in SHIPPING:
        return {"error": f"Unknown governorate. Use one of: {', '.join(SHIPPING)}"}
    quantities = {}
    for item in items:  # the same item twice becomes one line
        quantities[item["sku"]] = quantities.get(item["sku"], 0) + int(item["quantity"])
    if not quantities:
        return {"error": "The order is empty."}

    lines = []
    for sku, quantity in quantities.items():
        row = db.execute("SELECT * FROM items WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            return {"error": f"No item has the code {sku}. Search for it first."}
        if not 1 <= quantity <= MAX_QUANTITY:
            return {"error": f"Quantity must be 1 to {MAX_QUANTITY}. The owner handles bigger orders."}
        if row["stock"] < quantity:
            return {"error": f"Only {row['stock']} left of {row['name_en']} {row['color_en']} {row['size']}."}
        lines.append({
            "sku": sku, "name": row["name_en"], "color": row["color_en"], "size": row["size"],
            "quantity": quantity, "price": row["price"], "line_total": row["price"] * quantity,
        })
    products = sum(line["line_total"] for line in lines)
    shipping = SHIPPING[governorate]
    return {"lines": lines, "products": products, "shipping": shipping, "total": products + shipping}


def clean_phone(phone):
    """Return an Egyptian mobile number like 01012345678, or None if it is wrong."""
    digits = phone.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    digits = re.sub(r"\D", "", digits)
    digits = re.sub(r"^(0020|20)(?=1)", "0", digits)
    return digits if re.fullmatch(r"01[0125]\d{8}", digits) else None


def create_order(db, name, phone, governorate, address, items):
    """Save the order and take the items out of stock."""
    phone = clean_phone(phone)
    if phone is None:
        return {"error": "The phone number is wrong. It needs 11 digits, like 01012345678."}
    if len(name.strip()) < 2 or len(address.strip()) < 10:
        return {"error": "The name or the address is too short for delivery."}
    quote = quote_order(db, items, governorate)
    if "error" in quote:
        return quote

    try:
        with db:  # everything below is saved together, or nothing is
            db.execute(
                """INSERT INTO customers (phone, name) VALUES (?, ?)
                   ON CONFLICT (phone) DO UPDATE SET name = excluded.name""",
                (phone, name.strip()),
            )
            order_id = db.execute(
                "INSERT INTO orders (phone, address, shipping, total) VALUES (?, ?, ?, ?)",
                (phone, f"{governorate}, {address.strip()}", quote["shipping"], quote["total"]),
            ).lastrowid
            for line in quote["lines"]:
                db.execute("UPDATE items SET stock = stock - ? WHERE sku = ?",
                           (line["quantity"], line["sku"]))
                db.execute("INSERT INTO order_items VALUES (?, ?, ?, ?)",
                           (order_id, line["sku"], line["quantity"], line["price"]))
    except sqlite3.IntegrityError:
        return {"error": "Someone just bought the last one. Search again."}
    return {"order_id": order_id, "phone": phone, **quote}


if __name__ == "__main__":
    # Practice on a copy in memory, so the real shop.db does not change
    real, db = connect(), sqlite3.connect(":memory:")
    real.backup(db)
    real.close()
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")

    print("1) Search in Arabic, with a spelling mistake: هودى اسود")
    for item in search_products(db, "هودى", "اسود"):
        print(f"   {item['name']} {item['color']} {item['size']}, {item['price']} EGP, {item['left']} left")

    basket = [{"sku": "HOOD-BLK-L", "quantity": 2}, {"sku": "CAP-BLK-ONE", "quantity": 1}]
    quote = quote_order(db, basket, "Giza")
    print(f"\n2) 2 hoodies + 1 cap to Giza: {quote['products']} + {quote['shipping']} = {quote['total']} EGP")

    address = "12 Tahrir Street, Dokki"
    print("\n3) Wrong phone:   ", create_order(db, "Omar", "0101234", "Giza", address, basket))
    order = create_order(db, "Omar", "+20 101 234 5678", "Giza", address, basket)
    print(f"4) Order saved:    number {order['order_id']}, total {order['total']} EGP, phone {order['phone']}")
    print("5) Same order again:", create_order(db, "Omar", "01012345678", "Giza", address, basket))
    print("6) Sold out item:  ", quote_order(db, [{"sku": "HOOD-BLK-XL", "quantity": 1}], "Giza"))