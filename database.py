import csv
import sqlite3
from pathlib import Path

DB_FILE = "shop.db"
CATALOG = "products.csv"

TABLES = """
CREATE TABLE IF NOT EXISTS items (
    sku      TEXT PRIMARY KEY,                        -- one code per size and color
    name_en  TEXT NOT NULL,
    name_ar  TEXT NOT NULL,
    color_en TEXT NOT NULL,
    color_ar TEXT NOT NULL,
    size     TEXT NOT NULL,
    price    INTEGER NOT NULL CHECK (price > 0),      -- in EGP
    stock    INTEGER NOT NULL CHECK (stock >= 0)      -- can never go below zero
);

CREATE TABLE IF NOT EXISTS customers (
    phone     TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,             -- orders they received
    refused   INTEGER NOT NULL DEFAULT 0              -- orders they refused at the door
);

CREATE TABLE IF NOT EXISTS orders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    phone      TEXT NOT NULL REFERENCES customers (phone),
    address    TEXT NOT NULL,
    shipping   INTEGER NOT NULL,
    total      INTEGER NOT NULL,
    deposit    INTEGER NOT NULL DEFAULT 0,            -- asked before shipping, part of the total
    status     TEXT NOT NULL DEFAULT 'confirmed'
               CHECK (status IN ('waiting', 'confirmed', 'delivered', 'refused', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS order_items (
    order_id INTEGER NOT NULL REFERENCES orders (id),
    sku      TEXT NOT NULL REFERENCES items (sku),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    price    INTEGER NOT NULL                         -- the price on the day of the order
);
"""


def connect():
    """Open the database. Rows can be read by column name, like row["price"]."""
    db = sqlite3.connect(DB_FILE)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def load_catalog(db, path=CATALOG):
    """Copy the shop's product file into the database. Existing items are updated."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    with db:  # all rows are saved together, or none of them
        db.executemany(
            """INSERT INTO items VALUES
               (:sku, :name_en, :name_ar, :color_en, :color_ar, :size, :price, :stock)
               ON CONFLICT (sku) DO UPDATE SET
                   name_en = excluded.name_en, name_ar = excluded.name_ar,
                   color_en = excluded.color_en, color_ar = excluded.color_ar,
                   size = excluded.size, price = excluded.price, stock = excluded.stock""",
            rows,
        )
    return len(rows)


if __name__ == "__main__":
    db = connect()
    db.executescript(TABLES)
    count = load_catalog(db)
    print(f"{count} items loaded into {Path(DB_FILE).resolve()}\n")

    print("Black items in stock:")
    for item in db.execute(
        "SELECT * FROM items WHERE color_en = 'black' AND stock > 0 ORDER BY price"
    ):
        print(f"  {item['name_en']:<18} {item['size']:<9} {item['price']:>5} EGP   {item['stock']} left")

    print("\nTrying to sell 5 hoodies when only 3 are left:")
    try:
        db.execute("UPDATE items SET stock = stock - 5 WHERE sku = 'HOOD-BLK-L'")
    except sqlite3.IntegrityError as error:
        print("  The database refused:", error)
    db.close()