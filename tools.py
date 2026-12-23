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
DEPOSIT = 100  # EGP, only for customers who refused orders before
INSTAPAY = "demo-shop@instapay"  # not a real account, change it for each client


def words(text):
    """Split text into simple words, so أسود = اسود and T-Shirt = tshirt."""
    text = text.lower().replace("-", "")
    text = re.sub("[أإآ]", "ا", text).replace("ة", "ه").replace("ى", "ي")
    return [re.sub("^ال", "", word) for word in re.findall(r"\w+", text)]


def similar(a, b):
    """True for the same word, even with a small spelling mistake."""
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.7


def search_products(db, product="", color="", size=""):
    """Find items. If none of them is in stock, add what the shop has instead."""
    found, instead = [], []
    for item in db.execute("SELECT * FROM items ORDER BY name_en, color_en, size"):
        names = words(item["name_en"]) + words(item["name_ar"])
        colors = words(item["color_en"]) + words(item["color_ar"])
        if product and not any(similar(w, n) for w in words(product) for n in names):
            continue
        option = {
            "sku": item["sku"], "name": item["name_en"], "name_ar": item["name_ar"],
            "color": item["color_en"], "size": item["size"], "price": item["price"],
            "in_stock": item["stock"] > 0, "left": item["stock"],
        }
        right_color = not color or any(similar(w, c) for w in words(color) for c in colors)
        right_size = not size or size.strip().lower() == item["size"].lower()
        if right_color and right_size:
            found.append(option)
        elif product and item["stock"] > 0:
            instead.append({**option, "note": "Not what he asked for. Offer it instead."})
    if any(option["in_stock"] for option in found):
        return found
    return found + instead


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


def needs_deposit(db, phone):
    """True if this customer refused more orders than he received."""
    customer = db.execute("SELECT * FROM customers WHERE phone = ?", (phone,)).fetchone()
    return customer is not None and customer["refused"] > customer["delivered"]


def create_order(db, name, phone, governorate, address, items):
    """Save the order and take the items out of stock. A risky order waits for a deposit."""
    phone = clean_phone(phone)
    if phone is None:
        return {"error": "The phone number is wrong. It needs 11 digits, like 01012345678."}
    if len(name.strip()) < 2 or len(address.strip()) < 10:
        return {"error": "The name or the address is too short for delivery."}
    quote = quote_order(db, items, governorate)
    if "error" in quote:
        return quote
    deposit = DEPOSIT if needs_deposit(db, phone) else 0
    status = "waiting" if deposit else "confirmed"

    try:
        with db:  # everything below is saved together, or nothing is
            db.execute(
                """INSERT INTO customers (phone, name) VALUES (?, ?)
                   ON CONFLICT (phone) DO UPDATE SET name = excluded.name""",
                (phone, name.strip()),
            )
            order_id = db.execute(
                """INSERT INTO orders (phone, address, shipping, total, deposit, status)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (phone, f"{governorate}, {address.strip()}", quote["shipping"], quote["total"],
                 deposit, status),
            ).lastrowid
            for line in quote["lines"]:
                db.execute("UPDATE items SET stock = stock - ? WHERE sku = ?",
                           (line["quantity"], line["sku"]))
                db.execute("INSERT INTO order_items VALUES (?, ?, ?, ?)",
                           (order_id, line["sku"], line["quantity"], line["price"]))
    except sqlite3.IntegrityError:
        return {"error": "Someone just bought the last one. Search again."}
    result = {"order_id": order_id, "phone": phone, "status": status, **quote}
    if deposit:
        result["deposit"] = {
            "amount": deposit, "send_to": INSTAPAY, "cash_on_delivery": quote["total"] - deposit,
            "note": "Politely say the order ships only after this deposit arrives by InstaPay. "
                    "If he asks why, say an earlier order on this number was not received.",
        }
    return result


if __name__ == "__main__":
    # Practice on a copy in memory, so the real shop.db does not change
    real, db = connect(), sqlite3.connect(":memory:")
    real.backup(db)
    real.close()
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")

    print("1) A white cap (sold out), so what do we offer?")
    for item in search_products(db, "كاب", "أبيض"):
        print(f"   {item['name']} {item['color']}, {item['price']} EGP, {item['left']} left  {item.get('note', '')}")

    address = "12 Tahrir Street, Dokki"
    cap = [{"sku": "CAP-BLK-ONE", "quantity": 1}]
    order = create_order(db, "Omar", "01012345678", "Giza", address, cap)
    print(f"\n2) New customer:       order {order['order_id']} is {order['status']}, total {order['total']} EGP")

    db.execute("INSERT INTO customers VALUES ('01112345678', 'Ali', 0, 1)")
    order = create_order(db, "Ali", "01112345678", "Giza", address, cap)
    print(f"3) Refused 1 before:   order {order['order_id']} is {order['status']}, "
          f"deposit {order['deposit']['amount']}, then {order['deposit']['cash_on_delivery']} in cash")

    db.execute("INSERT INTO customers VALUES ('01212345678', 'Mona', 5, 1)")
    order = create_order(db, "Mona", "01212345678", "Giza", address, cap)
    print(f"4) Received 5 before:  order {order['order_id']} is {order['status']}, no deposit")

    print("\n5) Wrong phone:   ", create_order(db, "Omar", "0101234", "Giza", address, cap))
    print("6) Sold out item: ", quote_order(db, [{"sku": "HOOD-BLK-XL", "quantity": 1}], "Giza"))