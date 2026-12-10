import os
import io
import uuid
import sqlite3
import logging
import threading
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
import qrcode
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ================= CONFIGURATION =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

EVENT_NAME = "VIP NIGHT PARTY 🔥"
EVENT_VENUE = "Minas Hotel / Club"
EVENT_DATE = "Saturday | 9:00 PM"

CBE_ACCOUNT = "1000606060506"
TELEBIRR_ACCOUNT = "+251 97 670 1203"
ACCOUNT_NAME = "Yabsira Adamu"

TICKET_TIERS = {
    "reg": {"name": "🎟️ Regular Pass", "price": 300},
    "vip": {"name": "👑 VIP Pass", "price": 800},
    "vvip": {"name": "🍾 VVIP Table", "price": 2500},
}

DB_FILE = "event_tickets.db"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ================= RENDER FREE WEB SERVICE KEEP-ALIVE =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running!")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


# ================= DATABASE SETUP =================
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS event_tickets (
            ticket_code TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT,
            tier_key TEXT NOT NULL,
            tier_name TEXT NOT NULL,
            price INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'awaiting_receipt',
            receipt_file_id TEXT,
            created_at TEXT,
            used_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            lang TEXT DEFAULT 'am'
        )
    """)
    conn.commit()
    conn.close()


def get_lang(user_id: int) -> str:
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else "am"


def set_lang(user_id: int, lang: str):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO users (user_id, lang) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang",
        (user_id, lang),
    )
    conn.commit()
    conn.close()


def create_pending_ticket(user_id: int, username: str, full_name: str, tier_key: str) -> str:
    code = f"TKT-{uuid.uuid4().hex[:8].upper()}"
    tier = TICKET_TIERS[tier_key]
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM event_tickets WHERE user_id = ? AND status = 'awaiting_receipt'", (user_id,))
    c.execute(
        """
        INSERT INTO event_tickets (ticket_code, user_id, username, full_name, tier_key, tier_name, price, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_receipt', ?)
        """,
        (code, user_id, username, full_name, tier_key, tier["name"], tier["price"], datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()
    return code


def get_awaiting_ticket(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT ticket_code, tier_name, price FROM event_tickets WHERE user_id = ? AND status = 'awaiting_receipt' LIMIT 1",
        (user_id,),
    )
    row = c.fetchone()
    conn.close()
    return row


def attach_receipt(ticket_code: str, file_id: str):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "UPDATE event_tickets SET status = 'pending', receipt_file_id = ? WHERE ticket_code = ?",
        (file_id, ticket_code),
    )
    conn.commit()
    conn.close()


def approve_or_reject_ticket(ticket_code: str, approve: bool):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT user_id, tier_name, price, full_name FROM event_tickets WHERE ticket_code = ?", (ticket_code,))
    row = c.fetchone()
    if not row:
        conn.close()
        return None
    new_status = "approved" if approve else "rejected"
    c.execute("UPDATE event_tickets SET status = ? WHERE ticket_code = ?", (new_status, ticket_code))
    conn.commit()
    conn.close()
    return row


def get_user_approved_tickets(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT ticket_code, tier_name, status FROM event_tickets WHERE user_id = ? AND status IN ('pending', 'approved', 'used')",
        (user_id,),
    )
    rows = c.fetchall()
    conn.close()
    return rows


def verify_and_checkin(ticket_code: str):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT ticket_code, full_name, tier_name, price, status, used_at FROM event_tickets WHERE ticket_code = ?",
        (ticket_code,),
    )
    row = c.fetchone()
    if not row:
        conn.close()
        return "not_found", None

    code, full_name, tier_name, price, status, used_at = row
    if status == "approved":
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute("UPDATE event_tickets SET status = 'used', used_at = ? WHERE ticket_code = ?", (now_str, code))
        conn.commit()
        conn.close()
        return "valid", (code, full_name, tier_name, price, now_str)
    elif status == "used":
        conn.close()
        return "already_used", (code, full_name, tier_name, price, used_at)
    else:
        conn.close()
        return "unpaid", (code, full_name, tier_name, price, status)


# ================= QR CODE GENERATOR =================
def generate_qr_image(bot_username: str, ticket_code: str) -> io.BytesIO:
    verify_url = f"https://t.me/{bot_username}?start=verify_{ticket_code}"
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(verify_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    bio.name = f"{ticket_code}.png"
    img.save(bio, "PNG")
    bio.seek(0)
    return bio


# ================= TEXTS =================
TEXTS = {
    "am": {
        "welcome": f"🎉 እንኳን ወደ *{EVENT_NAME}* ቲኬት መመዝገቢያ በደህና መጡ!\n📍 ቦታ: {EVENT_VENUE}\n🗓️ ቀን: {EVENT_DATE}\n\nቋንቋ ይምረጡ፦",
        "menu": f"🎉 *{EVENT_NAME}*\n📍 {EVENT_VENUE} | 🗓️ {EVENT_DATE}\n\nየሚፈልጉትን ይምረጡ፦",
        "buy_btn": "🎟️ ቲኬት ለመግዛት",
        "my_btn": "📲 የእኔ QR ቲኬቶች",
        "lang_btn": "🌐 Change Language",
        "choose_tier": "🎟️ የቲኬት ዓይነት ይምረጡ፦",
        "back": "⬅️ ተመለስ",
        "pay_msg": (
            "✅ *{tier}* ተመርጧል!\n"
            "🆔 መለያ: `{code}`\n"
            "💰 ዋጋ: *{price:,} ብር*\n\n"
            "ክፍያውን ከታች ባሉት አካውንቶች ያስተላልፉ፤ ከዚያም የክፍያ ደረሰኝ (Screenshot) ፎቶ እዚህ ይላኩ፦\n\n"
            "🏦 CBE: `{cbe}` ({name})\n"
            "📱 TeleBirr: `{telebirr}` ({name})"
        ),
        "no_pending": "⚠️ መጀመሪያ የቲኬት ዓይነት ይምረጡ! (/start ይጫኑ)",
        "receipt_sent": "📩 ደረሰኝዎ ለአድሚን ተልኳል! እንደተረጋገጠ የመግቢያ **QR Code ቲኬትዎ** እዚህ ይላክልዎታል።",
        "approved_caption": (
            "🎉 *ክፍያዎ ተረጋግጧል! ይኸው የመግቢያ QR ቲኬትዎ፦*\n\n"
            "🎪 ዝግጅት: *{event}*\n"
            "🎟️ ዓይነት: *{tier}*\n"
            "🆔 ኮድ: `{code}`\n"
            "📍 ቦታ: {venue}\n\n"
            "⚠️ *ማሳሰቢያ:* ይህ QR Code የሚያገለግለው ለአንድ ጊዜ መግቢያ ብቻ ነው — ለሌላ ሰው አያጋሩ!"
        ),
        "rejected_msg": "❌ ይቅርታ! የላኩት የክፍያ ደረሰኝ ተቀባይነት አላገኘም (`{code}`)። እባክዎ ትክክለኛ ደረሰኝ ይዘው እንደገና ይሞክሩ።",
        "no_tickets": "📭 እስካሁን የገዙት ቲኬት የለም።",
    },
    "en": {
        "welcome": f"🎉 Welcome to *{EVENT_NAME}* Ticket Bot!\n📍 Venue: {EVENT_VENUE}\n🗓️ Date: {EVENT_DATE}\n\nSelect your language:",
        "menu": f"🎉 *{EVENT_NAME}*\n📍 {EVENT_VENUE} | 🗓️ {EVENT_DATE}\n\nChoose an option:",
        "buy_btn": "🎟️ Buy Ticket",
        "my_btn": "📲 My QR Tickets",
        "lang_btn": "🌐 ቋንቋ ቀይር",
        "choose_tier": "🎟️ Select your ticket package:",
        "back": "⬅️ Back",
        "pay_msg": (
            "✅ *{tier}* selected!\n"
            "🆔 Ticket ID: `{code}`\n"
            "💰 Price: *{price:,} ETB*\n\n"
            "Transfer the payment to one of the accounts below, then send the payment receipt (Screenshot) photo right here:\n\n"
            "🏦 CBE: `{cbe}` ({name})\n"
            "📱 TeleBirr: `{telebirr}` ({name})"
        ),
        "no_pending": "⚠️ Please select a ticket tier first! (Press /start)",
        "receipt_sent": "📩 Receipt sent to admin! Once verified, your **QR Code Ticket** will be delivered right here.",
        "approved_caption": (
            "🎉 *Payment Verified! Here is your Entry QR Ticket:*\n\n"
            "🎪 Event: *{event}*\n"
            "🎟️ Package: *{tier}*\n"
            "🆔 Code: `{code}`\n"
            "📍 Venue: {venue}\n\n"
            "⚠️ *Note:* Valid for ONE-TIME entry only. Do not share this QR code!"
        ),
        "rejected_msg": "❌ Sorry! Your payment receipt was rejected (`{code}`). Please try again with a valid receipt.",
        "no_tickets": "📭 You don't have any tickets yet.",
    },
}


# ================= KEYBOARDS =================
def lang_kb():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🇪🇹 አማርኛ", callback_data="lang:am"),
                InlineKeyboardButton("🇬🇧 English", callback_data="lang:en"),
            ]
        ]
    )


def main_kb(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(t["buy_btn"], callback_data="menu:buy")],
            [InlineKeyboardButton(t["my_btn"], callback_data="menu:my")],
            [InlineKeyboardButton(t["lang_btn"], callback_data="menu:lang")],
        ]
    )


def tiers_kb(lang: str):
    t = TEXTS[lang]
    rows = [
        [InlineKeyboardButton(f"{info['name']} — {info['price']:,} ETB", callback_data=f"tier:{key}")]
        for key, info in TICKET_TIERS.items()
    ]
    rows.append([InlineKeyboardButton(t["back"], callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


# ================= HANDLERS =================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    args = context.args

    if args and args[0].startswith("verify_"):
        ticket_code = args[0].replace("verify_", "").strip()
        if user.id != ADMIN_ID and ADMIN_ID != 0:
            await update.message.reply_text("⛔ ይህ QR Code የሚነበበው በበር ተቆጣጣሪ (Admin) ስልክ ብቻ ነው።")
            return

        status, info = verify_and_checkin(ticket_code)
        if status == "valid":
            code, full_name, tier_name, price, now_str = info
            await update.message.reply_text(
                f"✅ *VALID TICKET — ግባ (ALLOW ENTRY)*\n\n"
                f"👤 ስም: *{full_name}*\n"
                f"🎟️ ቲኬት: *{tier_name}*\n"
                f"🆔 ኮድ: `{code}`\n"
                f"🕒 የገባበት ሰዓት: `{now_str}`",
                parse_mode="Markdown",
            )
        elif status == "already_used":
            code, full_name, tier_name, price, used_at = info
            await update.message.reply_text(
                f"⛔ *ALREADY USED! — አታስገባ (DENY ENTRY)*\n\n"
                f"⚠️ ይህ ቲኬት ቀድሞ ጥቅም ላይ ውሏል!\n"
                f"👤 ስም: *{full_name}*\n"
                f"🎟️ ቲኬት: *{tier_name}*\n"
                f"🆔 ኮድ: `{code}`\n"
                f"🕒 ቀድሞ የገባበት: `{used_at}`",
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text(f"❌ *INVALID OR UNPAID TICKET (`{ticket_code}`)*", parse_mode="Markdown")
        return

    await update.message.reply_text(TEXTS["am"]["welcome"], parse_mode="Markdown", reply_markup=lang_kb())


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    data = query.data
    lang = get_lang(user.id)
    t = TEXTS[lang]

    await query.answer()

    if data.startswith("lang:"):
        new_lang = data.split(":")[1]
        set_lang(user.id, new_lang)
        t = TEXTS[new_lang]
        await query.edit_message_text(t["menu"], parse_mode="Markdown", reply_markup=main_kb(new_lang))

    elif data == "menu:lang":
        await query.edit_message_text(TEXTS["am"]["welcome"], parse_mode="Markdown", reply_markup=lang_kb())

    elif data == "menu:home":
        await query.edit_message_text(t["menu"], parse_mode="Markdown", reply_markup=main_kb(lang))

    elif data == "menu:buy":
        await query.edit_message_text(t["choose_tier"], reply_markup=tiers_kb(lang))

    elif data.startswith("tier:"):
        tier_key = data.split(":")[1]
        tier = TICKET_TIERS[tier_key]
        username = f"@{user.username}" if user.username else "N/A"
        code = create_pending_ticket(user.id, username, user.full_name or "Guest", tier_key)

        msg = t["pay_msg"].format(
            tier=tier["name"],
            code=code,
            price=tier["price"],
            cbe=CBE_ACCOUNT,
            telebirr=TELEBIRR_ACCOUNT,
            name=ACCOUNT_NAME,
        )
        await query.edit_message_text(
            msg,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t["back"], callback_data="menu:buy")]]),
        )

    elif data == "menu:my":
        tickets = get_user_approved_tickets(user.id)
        if not tickets:
            await query.edit_message_text(
                t["no_tickets"],
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t["back"], callback_data="menu:home")]]),
            )
            return

        lines = ["📲 *Your Tickets:*\n"]
        for code, tier_name, st in tickets:
            badge = "✅ Active QR" if st == "approved" else ("✔️ Used" if st == "used" else "⏳ Pending")
            lines.append(f"• *{tier_name}* — `{code}` ({badge})")

        await query.edit_message_text(
            "\n".join(lines),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t["back"], callback_data="menu:home")]]),
        )

    elif data.startswith("evt_admin:"):
        if user.id != ADMIN_ID and ADMIN_ID != 0:
            await query.answer("⛔ Unauthorized", show_alert=True)
            return

        _, action, ticket_code = data.split(":")
        approve = action == "approve"
        info = approve_or_reject_ticket(ticket_code, approve)
        if not info:
            await query.answer("Ticket not found", show_alert=True)
            return

        buyer_id, tier_name, price, full_name = info
        badge = "✅ APPROVED & QR SENT" if approve else "❌ REJECTED"
        old_caption = query.message.caption or ""
        await query.edit_message_caption(caption=f"{old_caption}\n\n{badge}")

        b_lang = get_lang(buyer_id)
        bt = TEXTS[b_lang]
        if approve:
            bot_info = await context.bot.get_me()
            qr_bio = generate_qr_image(bot_info.username, ticket_code)
            caption = bt["approved_caption"].format(
                event=EVENT_NAME,
                tier=tier_name,
                code=ticket_code,
                venue=EVENT_VENUE,
            )
            await context.bot.send_photo(chat_id=buyer_id, photo=qr_bio, caption=caption, parse_mode="Markdown")
        else:
            await context.bot.send_message(
                chat_id=buyer_id,
                text=bt["rejected_msg"].format(code=ticket_code),
                parse_mode="Markdown",
            )


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    t = TEXTS[lang]

    pending = get_awaiting_ticket(user.id)
    if not pending:
        await update.message.reply_text(t["no_pending"])
        return

    ticket_code, tier_name, price = pending
    file_id = update.message.photo[-1].file_id
    attach_receipt(ticket_code, file_id)

    await update.message.reply_text(t["receipt_sent"], parse_mode="Markdown")

    if ADMIN_ID != 0:
        username = f"@{user.username}" if user.username else "N/A"
        caption = (
            f"🎟️ *አዲስ የፓርቲ ቲኬት ክፍያ (Event Ticket)*\n\n"
            f"👤 ስም: {user.full_name} ({username})\n"
            f"🆔 Ticket Code: `{ticket_code}`\n"
            f"👑 ዓይነት: *{tier_name}*\n"
            f"💰 መጠን: *{price:,} ብር*"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Approve & Send QR", callback_data=f"evt_admin:approve:{ticket_code}"),
                    InlineKeyboardButton("❌ Reject", callback_data=f"evt_admin:reject:{ticket_code}"),
                ]
            ]
        )
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=file_id,
            caption=caption,
            parse_mode="Markdown",
            reply_markup=kb,
        )


def main():
    init_db()
    start_health_server()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))

    logger.info("Event & VIP QR Ticket Bot is running...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
