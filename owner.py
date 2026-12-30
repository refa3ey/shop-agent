"""The owner's side: order alerts with buttons, stock, a weekly report, and chats he takes over himself."""
import re
import time

from database import connect
from sizes import SizeHelper
from stock import LOW

# What the owner can do with an order in each status
MOVES = {
    "waiting": ("confirmed", "cancelled"),
    "confirmed": ("delivered", "refused", "cancelled"),
}
BUTTON = {
    "confirmed": "💵 العربون وصل",
    "delivered": "✅ اتسلم",
    "refused": "❌ اترفض",
    "cancelled": "إلغاء الطلب",
}
STATUS = {
    "waiting": "⏳ مستني العربون، ماتشحنش لسه",
    "confirmed": "📦 مؤكد، جاهز للشحن",
    "delivered": "✅ اتسلم",
    "refused": "❌ العميل رفض يستلم",
    "cancelled": "🚫 ملغي",
}
ASK_FIRST = ("refused", "cancelled")  # these need a second tap, because a mistake is hard to fix
HANDOFF_TIME = 12 * 60 * 60  # seconds without a message, then the bot answers this customer again
BOT_IS_BACK = "رجعت معاك 👋 أقدر أساعدك في إيه؟\nI'm back 👋 How can I help you?"
COMMANDS = {"stock": "اللي خلص واللي قرب يخلص", "orders": "الطلبات المفتوحة", "report": "تقرير آخر 7 أيام",
            "sizes": "مقاسات المنتجات"}


def set_status(db, order_id, new):
    """Move an order to a new status. Returns False if that is not possible (any more)."""
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None or new not in MOVES.get(order["status"], ()):
        return False
    with db:  # everything below is saved together, or nothing is
        changed = db.execute("UPDATE orders SET status = ? WHERE id = ? AND status = ?",
                             (new, order_id, order["status"])).rowcount
        if not changed:
            return False
        if new in ("delivered", "refused"):  # this is how we know the risky customers later
            db.execute(f"UPDATE customers SET {new} = {new} + 1 WHERE phone = ?", (order["phone"],))
        if new in ("refused", "cancelled"):  # the pieces go back to the shop
            for line in db.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,)).fetchall():
                db.execute("UPDATE items SET stock = stock + ? WHERE sku = ?", (line["quantity"], line["sku"]))
    return True


def item_name(item):
    return f"{item['name_ar']}، {item['color_ar']}، {item['size']}"


def order_card(db, order_id):
    """Everything the owner needs to ship one order. Returns (text, status)."""
    order = db.execute("SELECT * FROM orders JOIN customers USING (phone) WHERE id = ?", (order_id,)).fetchone()
    lines = db.execute("""SELECT items.*, order_items.quantity, order_items.price AS paid
                          FROM order_items JOIN items USING (sku) WHERE order_id = ?""", (order_id,)).fetchall()
    cash, deposit = order["total"] - order["deposit"], order["deposit"]
    if order["delivered"] + order["refused"] == 0:
        history = "عميل جديد"
    else:
        history = f"استلم {order['delivered']} ورفض {order['refused']} قبل كده"

    text = [f"🛍 طلب رقم {order_id}", STATUS[order["status"]], "",
            f"الاسم: {order['name']} ({history})",
            f"الموبايل: {order['phone']}",
            f"العنوان: {order['address']}", ""]
    text += [f"• {item_name(line)} × {line['quantity']} = {line['paid'] * line['quantity']:,} جنيه" for line in lines]
    text += [f"التوصيل: {order['shipping']} جنيه", f"الإجمالي: {order['total']:,} جنيه"]
    if deposit:
        text.append(f"عربون {deposit} على InstaPay، والباقي {cash:,} كاش")
    return "\n".join(text), order["status"]


def order_buttons(order_id, status):
    buttons = [(BUTTON[new], f"{'ask_' if new in ASK_FIRST else ''}{new}:{order_id}") for new in MOVES.get(status, ())]
    return [buttons[:2], buttons[2:]]


def stock_line(item):
    return f"• {item_name(item)}: " + ("خلص" if item["stock"] == 0 else f"فاضل {item['stock']}")


def low_after_order(db, order_id):
    """The items of this order that are sold out or nearly sold out now."""
    items = db.execute("""SELECT items.* FROM items JOIN order_items USING (sku)
                          WHERE order_id = ? AND stock <= ? ORDER BY stock""", (order_id, LOW)).fetchall()
    return "⚠️ خلي بالك من المخزون:\n" + "\n".join(map(stock_line, items)) if items else ""


def stock_text(db):
    items = db.execute("SELECT * FROM items WHERE stock <= ? ORDER BY stock, name_ar", (LOW,)).fetchall()
    sold_out = [stock_line(item) for item in items if item["stock"] == 0]
    low = [stock_line(item) for item in items if item["stock"] > 0]
    if not items:
        return "كل المنتجات متوفرة 👍"
    return "\n".join([f"خلص ({len(sold_out)}):", *sold_out, "", f"قرب يخلص ({len(low)}):", *low])


def report_text(db, days=7):
    """The numbers of the last days. Counted by the database, not by the AI."""
    rows = db.execute("""SELECT status, COUNT(*) AS orders, SUM(total) AS money FROM orders
                         WHERE created_at >= datetime('now', ?) GROUP BY status""", (f"-{days} days",))
    count, money = {}, {}
    for row in rows:
        count[row["status"]], money[row["status"]] = row["orders"], row["money"]
    if not count:
        return f"مفيش طلبات في آخر {days} أيام."
    delivered, refused = count.get("delivered", 0), count.get("refused", 0)
    text = [f"📊 آخر {days} أيام", "",
            f"كل الطلبات: {sum(count.values())}",
            f"اتسلم: {delivered} ({money.get('delivered', 0):,} جنيه)",
            f"اترفض: {refused}",
            f"ملغي: {count.get('cancelled', 0)}",
            f"لسه مفتوح: {count.get('confirmed', 0) + count.get('waiting', 0)}"]
    if delivered + refused:
        text.append(f"نسبة الرفض: {100 * refused / (delivered + refused):.0f}%")
    best = db.execute("""SELECT items.name_ar, SUM(quantity) AS pieces
                         FROM order_items JOIN items USING (sku) JOIN orders ON orders.id = order_id
                         WHERE created_at >= datetime('now', ?) AND status NOT IN ('refused', 'cancelled')
                         GROUP BY items.name_ar ORDER BY pieces DESC LIMIT 1""", (f"-{days} days",)).fetchone()
    if best:
        text.append(f"الأكثر طلبا: {best['name_ar']} × {best['pieces']}")
    return "\n".join(text)


class Owner:
    """Sends messages to the shop owner, and does what his buttons and commands say."""

    def __init__(self, telegram, owner_id):
        self.telegram = telegram
        self.id = owner_id
        self.handoffs = {}  # customers the owner talks to himself: chat number -> time of the last message
        if self.id:
            self.sizes = SizeHelper(telegram, owner_id)
            self.telegram.call("setMyCommands", scope={"type": "chat", "chat_id": self.id},
                               commands=[{"command": c, "description": d} for c, d in COMMANDS.items()])

    def new_order(self, order_id):
        if not self.id:
            print(f"New order {order_id}, but OWNER_ID is missing from the .env file")
            return
        db = connect()
        self.send_order(db, order_id)
        warning = low_after_order(db, order_id)
        if warning:
            self.telegram.send(self.id, warning)
        db.close()

    def send_order(self, db, order_id):
        text, status = order_card(db, order_id)
        self.telegram.send(self.id, text, order_buttons(order_id, status))

    def command(self, text):
        """Answer his commands, and his answers about sizes. Returns False for any other message."""
        name = text.lstrip("/")
        if text == "/start":
            self.sizes.now = None
        if text and not text.startswith("/") and self.sizes.now:
            self.sizes.answer(text)
            return True
        if not text.startswith("/") or name not in COMMANDS:
            return False
        db = connect()
        if name == "stock":
            self.telegram.send(self.id, stock_text(db))
        elif name == "sizes":
            self.sizes.menu(db)
        elif name == "report":
            self.telegram.send(self.id, report_text(db))
        else:
            orders = db.execute("SELECT id FROM orders WHERE status IN ('waiting', 'confirmed') ORDER BY id").fetchall()
            self.telegram.send(self.id, f"الطلبات المفتوحة: {len(orders)}")
            for order in orders[:10]:
                self.send_order(db, order["id"])
        db.close()
        return True

    # ---------- Chats the owner takes over ----------

    def has(self, chat_id):
        """True while the owner talks to this customer and the bot stays quiet."""
        return time.time() - self.handoffs.get(chat_id, 0) < HANDOFF_TIME

    def tell(self, chat_id, name, text):
        """Show the owner a customer's message. He answers with Telegram's Reply."""
        self.handoffs[chat_id] = time.time()
        # The number must come first: answer() reads it to know who gets the reply
        self.telegram.send(self.id, f"💬 #{chat_id} {name}\n{text}", [[("🤖 رجع البوت", f"release:{chat_id}")]])

    def take_chat(self, chat_id, name, reason, last_messages):
        self.tell(chat_id, name, f"🙋 العميل محتاجك: {reason}\n\nآخر الكلام:\n{last_messages}\n\n"
                                 "عشان ترد عليه، اعمل Reply على الرسالة دي. البوت ساكت لحد ما ترجعه.")

    def tell_file(self, chat_id, name, message):
        self.tell(chat_id, name, "بعت صورة أو ملف 👇 " + message.get("caption", ""))
        self.telegram.call("copyMessage", chat_id=self.id, from_chat_id=chat_id,
                           message_id=message["message_id"], caption=f"💬 #{chat_id} {name}")

    def answer(self, message):
        """Send the owner's Reply to the customer. Returns False if it is not such a reply."""
        old = message.get("reply_to_message", {})
        customer = re.match(r"💬 #(\d+)", old.get("text") or old.get("caption") or "")
        if not customer or not old.get("from", {}).get("is_bot"):
            return False
        chat_id = int(customer[1])
        self.handoffs[chat_id] = time.time()
        if "text" in message:
            sent = self.telegram.send(chat_id, "👤 " + message["text"])
        else:
            sent = self.telegram.call("copyMessage", chat_id=chat_id, from_chat_id=self.id,
                                      message_id=message["message_id"])
        if sent is None:
            self.telegram.send(self.id, "الرسالة ماوصلتش للعميل. جرب تاني.")
        return True

    def release(self, chat_id, query):
        """The owner is finished, so the bot answers this customer again."""
        if self.handoffs.pop(chat_id, None):
            self.telegram.send(chat_id, BOT_IS_BACK)
        self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text="البوت رجع يرد على العميل")

    def press(self, query):
        """The owner tapped a button. Returns the customer's chat number if the bot should start fresh with him."""
        if query["from"]["id"] != self.id or "message" not in query:
            self.telegram.call("answerCallbackQuery", callback_query_id=query["id"])
            return  # only the real owner can change orders
        action, order_id = query["data"].split(":")
        order_id, note = int(order_id), ""
        if action == "release":
            self.release(order_id, query)
            return order_id
        if action.startswith("sizes"):
            note = self.sizes.press(action, order_id)
            self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text=note)
            return
        db = connect()
        text, status = order_card(db, order_id)
        if action.startswith("ask_") and action[4:] in MOVES.get(status, ()):
            new = action[4:]
            text += "\n\n" + ("متأكد إن العميل رفض الطلب؟" if new == "refused" else "متأكد إنك عايز تلغي الطلب؟")
            buttons = [[("أيوه، متأكد", f"{new}:{order_id}"), ("رجوع", f"back:{order_id}")]]
        else:
            if action != "back":
                note = "تمام، اتسجل" if set_status(db, order_id, action) else "الطلب ده اتغير قبل كده"
            text, status = order_card(db, order_id)
            buttons = order_buttons(order_id, status)
        db.close()
        self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text=note)
        self.telegram.edit(self.id, query["message"]["message_id"], text, buttons)