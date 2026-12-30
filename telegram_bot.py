import os
import queue
import threading
import time
from collections import Counter

import httpx
from dotenv import load_dotenv

from agent import SHOP_NAME, SHOP_NAME_AR, ShopAgent, make_client
from database import connect
from owner import Owner

FORGET_AFTER = 60 * 60  # seconds without a message, then the chat starts fresh
DAILY_LIMIT = 60  # messages per customer, so nobody can waste your Gemini quota
MAX_LENGTH = 1000  # letters in one message
CLOSE = None  # put this in an inbox to end that chat

WELCOME = (f"أهلاً بيك في {SHOP_NAME_AR}! 👋 بتدور على إيه؟\n\n"
           f"Welcome to {SHOP_NAME}! What are you looking for?")
TEXT_ONLY = "ممكن تكتبلي رسالة؟ مش بقدر أفتح الصور أو الصوت.\nPlease write a message. I can't open photos or voice."
TOO_LONG = "الرسالة طويلة شوية، ممكن تختصرها؟\nThat message is too long. Can you make it shorter?"
TOO_MANY = "وصلت للحد الأقصى من الرسايل النهارده، كلمنا بكرة.\nYou reached today's message limit. Please write again tomorrow."
PROBLEM = "في مشكلة صغيرة عندنا، جرب تاني بعد دقيقة.\nWe have a small problem. Please try again in a minute."


def keyboard(rows):
    """[[(text, data), ...], ...] -> the buttons under a message, the way Telegram wants them."""
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row]
                                for row in rows if row]}


class Telegram:
    """The Telegram actions we need."""

    def __init__(self, token):
        self.web = httpx.Client(base_url=f"https://api.telegram.org/bot{token}/", timeout=60)

    def call(self, method, /, **data):
        """Ask Telegram to do something. Returns None if it fails."""
        try:
            answer = self.web.post(method, json=data).json()
        except (httpx.HTTPError, ValueError) as problem:
            print(f"Telegram connection problem: {type(problem).__name__}")
            return None
        if not answer["ok"]:
            print(f"Telegram refused {method}: {answer['description']}")
            return None
        return answer["result"]

    def new_messages(self, after):
        """Wait up to 50 seconds for new messages and button taps."""
        return self.call("getUpdates", offset=after, timeout=50, allowed_updates=["message", "callback_query"])

    def typing(self, chat_id):
        self.call("sendChatAction", chat_id=chat_id, action="typing")

    def send(self, chat_id, text, buttons=()):
        extra = {"reply_markup": keyboard(buttons)} if buttons else {}
        return self.call("sendMessage", chat_id=chat_id, text=text[:4096], **extra)  # Telegram's limit

    def edit(self, chat_id, message_id, text, buttons=()):
        self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                  reply_markup=keyboard(buttons))


class TelegramAgent(ShopAgent):
    """The same agent, but it remembers its new orders, so we can tell the owner."""

    def __init__(self, client, db, has_owner):
        super().__init__(client, db, has_owner)
        self.new_orders = []

    def use_tool(self, name, args):
        result = super().use_tool(name, args)
        if name == "create_order" and "order_id" in result:
            self.new_orders.append(result["order_id"])
        return result


class Chat(threading.Thread):
    """One customer. Each has his own agent, so nobody waits for another customer."""

    def __init__(self, chat_id, name, telegram, gemini, owner):
        super().__init__(daemon=True)
        self.customer = name
        self.owner = owner
        self.chat_id = chat_id
        self.telegram = telegram
        self.gemini = gemini
        self.inbox = queue.Queue()

    def next_messages(self):
        """Wait for a message, then take everything he wrote, so we answer it all together."""
        messages = [self.inbox.get(timeout=FORGET_AFTER)]
        time.sleep(1)  # people often send two or three short messages in a row
        while not self.inbox.empty():
            messages.append(self.inbox.get())
        return messages

    def keep_typing(self, done):
        """Show "typing..." until the answer is ready. Telegram hides it after 5 seconds."""
        self.telegram.typing(self.chat_id)
        while not done.wait(4):
            self.telegram.typing(self.chat_id)

    def run(self):
        db = connect()
        agent = TelegramAgent(self.gemini, db, has_owner=bool(self.owner.id))
        while True:
            try:
                messages = self.next_messages()
            except queue.Empty:
                break
            if CLOSE in messages:
                break
            if self.owner.has(self.chat_id):  # the owner answers this customer now
                self.owner.tell(self.chat_id, self.customer, "\n".join(messages))
                continue
            start, done = time.time(), threading.Event()
            threading.Thread(target=self.keep_typing, args=(done,), daemon=True).start()
            try:
                answer = agent.reply("\n".join(messages))
                print(f"Answered in {time.time() - start:.1f} seconds")
            except Exception as problem:  # the bot must keep running for the others
                print(f"Agent problem: {type(problem).__name__} {getattr(problem, 'code', '')}")
                answer, agent.extra = agent.extra or PROBLEM, ""
                if agent.new_orders:  # the order was saved before the problem, so he must not order again
                    number = agent.new_orders[-1]
                    answer = f"طلبك اتسجل برقم {number}.\nYour order {number} is saved.\n\n" + answer.replace(PROBLEM, "")
            done.set()
            self.telegram.send(self.chat_id, answer)
            while agent.new_orders:  # also when Gemini failed after saving the order
                self.owner.new_order(agent.new_orders.pop(0))
            if agent.needs_owner:
                self.owner.take_chat(self.chat_id, self.customer, agent.needs_owner, agent.last_messages())
                agent.needs_owner = ""
        db.close()


class Bot:
    def __init__(self, telegram, gemini, owner):
        self.telegram = telegram
        self.gemini = gemini
        self.owner = owner
        self.chats = {}
        self.used = Counter()  # messages per customer per day

    def handle(self, message):
        """Decide what to do with one message."""
        if message["chat"]["type"] != "private":
            return  # do not answer inside groups
        chat_id = message["chat"]["id"]
        text = message.get("text", "").strip()
        if text == "/id":  # the owner needs this number once, for the .env file
            self.telegram.send(chat_id, f"Your Telegram ID: {chat_id}")
            return
        if chat_id == self.owner.id and (self.owner.answer(message) or self.owner.command(text)):
            return
        name = message.get("from", {}).get("first_name", "")
        today = (chat_id, time.strftime("%Y-%m-%d"))
        self.used[today] += 1
        if self.used[today] > DAILY_LIMIT:
            if self.used[today] == DAILY_LIMIT + 1:  # say it once, then stay quiet
                self.telegram.send(chat_id, TOO_MANY)
        elif text == "/start":  # forget the old chat and begin again
            self.owner.handoffs.pop(chat_id, None)
            self.close_chat(chat_id)
            self.telegram.send(chat_id, WELCOME)
        elif not text and self.owner.has(chat_id):
            self.owner.tell_file(chat_id, name, message)
        elif not text:
            self.telegram.send(chat_id, TEXT_ONLY)
        elif len(text) > MAX_LENGTH:
            self.telegram.send(chat_id, TOO_LONG)
        else:
            if chat_id not in self.chats or not self.chats[chat_id].is_alive():
                self.chats[chat_id] = Chat(chat_id, name, self.telegram, self.gemini, self.owner)
                self.chats[chat_id].start()
            self.chats[chat_id].inbox.put(text)

    def close_chat(self, chat_id):
        """The next message of this customer starts a new conversation."""
        if chat_id in self.chats:
            self.chats.pop(chat_id).inbox.put(CLOSE)

    def run(self):
        after = 0
        while True:
            updates = self.telegram.new_messages(after)
            if updates is None:
                time.sleep(5)
                continue
            for update in updates:
                after = update["update_id"] + 1
                try:
                    if "message" in update:
                        self.handle(update["message"])
                    elif "callback_query" in update:
                        finished = self.owner.press(update["callback_query"])
                        if finished:
                            self.close_chat(finished)
                except Exception as problem:  # one bad message must not close the shop
                    print(f"Bot problem: {type(problem).__name__}: {problem}")


if __name__ == "__main__":
    load_dotenv()
    token = os.getenv("TELEGRAM_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_TOKEN is missing from the .env file")
    telegram = Telegram(token)
    me = telegram.call("getMe")
    if me is None:
        raise SystemExit("Telegram did not accept the token. Check it in the .env file.")
    owner_id = os.getenv("OWNER_ID", "").strip()
    owner = Owner(telegram, int(owner_id) if owner_id.isdigit() else None)
    print(f"{SHOP_NAME} is open at https://t.me/{me['username']}  (Ctrl + C to close)")
    if not owner.id:
        print("OWNER_ID is missing. Send /id to the bot, then add the number to the .env file.")
    try:
        bot = threading.Thread(target=Bot(telegram, make_client(), owner).run, daemon=True)
        bot.start()
        while bot.is_alive():
            time.sleep(1)  # keeps Ctrl + C working
    except KeyboardInterrupt:
        print("The shop is closed.")