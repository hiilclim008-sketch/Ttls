import logging
import os
import random
import io
import html
import sqlite3
import asyncio
from datetime import datetime
from threading import Thread

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from flask import Flask

# ================= CONFIGURATION (ENVIRONMENT VARIABLES) =================
# Render / Railway / Replit -> Environment / Secrets me ye 2 values daalo:
#   BOT_TOKEN = apna bot token (BotFather se)
#   ADMIN_ID  = apni Telegram numeric user id
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID_RAW = os.environ.get("ADMIN_ID")
PORT = int(os.environ.get("PORT", 8080))

if not BOT_TOKEN:
    raise SystemExit("❌ BOT_TOKEN environment variable set nahi hai! Host ki Environment Variables settings me add karo.")
if not ADMIN_ID_RAW:
    raise SystemExit("❌ ADMIN_ID environment variable set nahi hai! Apni Telegram numeric user ID daalo (e.g. @userinfobot se le sakte ho).")

try:
    ADMIN_ID = int(ADMIN_ID_RAW)
except ValueError:
    raise SystemExit("❌ ADMIN_ID sirf number hona chahiye (apni Telegram user ID).")
# ===========================================================================

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ================= KEEP-ALIVE WEB SERVER (Render web-service + UptimeRobot) =================
flask_app = Flask(__name__)
START_TIME = datetime.utcnow()


@flask_app.route("/")
def home():
    uptime = datetime.utcnow() - START_TIME
    return f"✅ Bot is alive!<br>Uptime: {str(uptime).split('.')[0]}"


@flask_app.route("/ping")
def ping():
    # UptimeRobot (ya koi bhi cron pinger) isi URL ko har 5 min me hit karega
    # taki free-tier host bot ko sula na de.
    return "pong", 200


def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT)


def keep_alive():
    t = Thread(target=run_flask, daemon=True)
    t.start()


# ================= DATABASE SETUP =================
def init_db():
    connection = sqlite3.connect("bot_data.db", check_same_thread=False)
    cur = connection.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_name TEXT, joined TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS banned_users (user_id INTEGER PRIMARY KEY)")
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS user_stats (user_id INTEGER PRIMARY KEY, generations INTEGER DEFAULT 0)")

    cur.execute('INSERT OR IGNORE INTO settings (key, value) VALUES ("maintenance", "0")')
    cur.execute('INSERT OR IGNORE INTO settings (key, value) VALUES ("max_limit", "5000")')
    cur.execute('INSERT OR IGNORE INTO settings (key, value) VALUES ("total_generates", "0")')
    connection.commit()
    return connection


conn = init_db()
c = conn.cursor()


def get_setting(key):
    c.execute("SELECT value FROM settings WHERE key = ?", (key,))
    result = c.fetchone()
    return result[0] if result else None


def update_setting(key, value):
    c.execute("UPDATE settings SET value = ? WHERE key = ?", (str(value), key))
    conn.commit()


def bump_user_generations(user_id):
    c.execute("INSERT INTO user_stats (user_id, generations) VALUES (?, 1) "
              "ON CONFLICT(user_id) DO UPDATE SET generations = generations + 1", (user_id,))
    conn.commit()


def get_user_generations(user_id):
    c.execute("SELECT generations FROM user_stats WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    return row[0] if row else 0


# ================= CORE LOGIC & FONTS =================
EMOJI_SETS = {
    "love": ["❤️", "💖", "💕", "💘", "💓", "💗", "💞", "🌹", "😍", "🥰"],
    "angry": ["😡", "🤬", "👿", "💢", "😤", "🔥", "⚡"],
    "sad": ["🥺", "😭", "💔", "😢", "🌧️", "😞", "😿"],
}

FONT_LABELS = {
    "bold": "𝐁𝐨𝐥𝐝", "italic": "𝘐𝘵𝘢𝘭𝘪𝘤", "monospace": "𝙼𝚘𝚗𝚘𝚜𝚙𝚊𝚌𝚎", "script": "𝒮𝒸𝓇𝒾𝓅𝓉",
    "circled": "Ⓒⓘⓡⓒⓛⓔⓓ", "squared": "🅂🅀🅄🄰🅁🄴🄳", "small_cap": "sᴍᴀʟʟ ᴄᴀᴘ", "reverse": "ǝsɹǝʌǝᴚ",
    "underline": "U̲n̲d̲e̲r̲l̲i̲n̲e̲", "crazy": "cRaZy cAsE", "strike": "S̶t̶r̶i̶k̶e̶", "wide": "Ｗｉｄｅ",
}


def convert_font(text, font_type):
    std = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    fonts = {
        "bold": "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵",
        "italic": "𝘈𝘉𝘊𝘋𝘌𝘍𝘎𝘏𝘐𝘑𝘒𝘓𝘔𝘕𝘖𝘗𝘘𝘙𝘚𝘛𝘜𝘝𝘞𝘟𝘠𝘡𝘢𝘣𝘤𝘥𝘦𝘧𝘨𝘩𝘪𝘫𝘬𝘭𝘮𝘯𝘰𝘱𝘲𝘳𝘴𝘵𝘶𝘷𝘸𝘹𝘺𝘻0123456789",
        "monospace": "𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿",
        "script": "𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵𝒶𝒷𝒸𝒹ℯ𝒻ℊ𝒽𝒾𝒿𝓀𝓁𝓂𝓃ℴ𝓅𝓆𝓇𝓈𝓉𝓊𝓋𝓌𝓍𝓎𝓏0123456789",
        "circled": "ⒶⒷⒸⒹⒺⒻⒼⒽⒾⒿⓀⓁⓂⓃⓄⓅⓆⓇⓈⓉⓊⓋⓌⓍⓎⓏⓐⓑⓒⓓⓔⓕⓖⓗⓘⓙⓚⓛⓜⓝⓞⓟⓠⓡⓢⓣⓤⓥⓦⓧⓨⓩ⓪①②③④⑤⑥⑦⑧⑨",
        "squared": "🄰🄱🄲🄳🄴🄵🄶🄷🄸🄹🄺🄻🄼🄽🄾🄿🅀🅁🅂🅃🅄🅅🅆🅇🅈🅉🄰🄱🄲🄳🄴🄵🄶🄷🄸🄹🄺🄻🄼🄽🄾🄿🅀🅁🅂🅃🅄🅅🅆🅇🅈🅉0123456789",
        "small_cap": "ABCDEFGHIJKLMNOPQRSTUVWXYZᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ0123456789",
        "wide": "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ０１２３４５６７８９",
    }

    if font_type in fonts:
        mapping = str.maketrans(std, fonts[font_type])
        return text.translate(mapping)
    elif font_type == "reverse":
        return text[::-1]
    elif font_type == "underline":
        return "".join([ch + "\u0332" for ch in text])
    elif font_type == "strike":
        return "".join([ch + "\u0336" for ch in text])
    elif font_type == "crazy":
        return "".join([ch.upper() if i % 2 == 0 else ch.lower() for i, ch in enumerate(text)])
    return text


# ================= USER ACCESS =================
async def check_user_access(user_id):
    c.execute("SELECT user_id FROM banned_users WHERE user_id = ?", (user_id,))
    return c.fetchone() is None


def main_menu_keyboard():
    """Poora feature menu — sab buttons ek saath, start se hi visible."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ Normal Repeat Mode", callback_data="mode_normal")],
        [InlineKeyboardButton("✨ Stylish Fonts Mode", callback_data="mode_font")],
        [InlineKeyboardButton("🫣 Spoiler Mode", callback_data="mode_spoiler")],
        [InlineKeyboardButton("📄 Export to TXT File", callback_data="mode_txt")],
        [InlineKeyboardButton("🔎 Preview All Fonts", callback_data="preview_fonts")],
        [InlineKeyboardButton("📊 My Stats", callback_data="my_stats"),
         InlineKeyboardButton("❓ Help", callback_data="help_btn")],
    ])


# ================= TYPING-EFFECT WELCOME =================
async def typing_welcome(update: Update, full_text: str, keyboard):
    """Message progressively type-hoti hui dikhti hai, phir final text + full button menu aata hai."""
    msg = await update.message.reply_text("✍️")
    shown = ""
    step = max(1, len(full_text) // 25)  # ~25 edits total, flood-limit se bachne ke liye
    for i in range(0, len(full_text), step):
        shown = full_text[: i + step]
        try:
            await msg.edit_text(shown + " ▌")
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except BadRequest:
            pass
        await asyncio.sleep(0.05)
    try:
        await msg.edit_text(full_text, reply_markup=keyboard)
    except BadRequest:
        await update.message.reply_text(full_text, reply_markup=keyboard)


# ================= COMMAND HANDLERS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not await check_user_access(user.id):
        return

    if get_setting("maintenance") == "1" and user.id != ADMIN_ID:
        await update.message.reply_text("🛠️ Bot is currently under maintenance. Please try again later!")
        return

    c.execute("INSERT OR IGNORE INTO users (user_id, first_name, joined) VALUES (?, ?, ?)",
              (user.id, user.first_name or "User", datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    context.user_data.clear()

    name = html.escape(user.first_name or "Friend")
    welcome_text = (
        f"👋 Welcome, {name}!\n\n"
        f"✨ Main Advanced Text Repeater Bot hoon.\n"
        f"Niche menu se koi bhi feature mode select karo aur shuru karo 🚀"
    )
    await typing_welcome(update, welcome_text, main_menu_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 <b>How to use:</b>\n\n"
        "1️⃣ /start karo aur ek mode choose karo\n"
        "2️⃣ Apna text bhejo\n"
        "3️⃣ Repeat count bhejo\n"
        "4️⃣ Emoji style aur ending format choose karo\n"
        "5️⃣ Result milega — agar bahut bada ho to TXT file ban jayegi\n\n"
        "Commands:\n"
        "/start — Bot shuru karo / menu dekho\n"
        "/help — Ye message\n"
        "/cancel — Chal rahe process ko cancel karo\n"
        "/stats — Apne total generations dekho"
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="HTML")
    else:
        await update.callback_query.edit_message_text(text, parse_mode="HTML")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Process cancel ho gaya. /start se dobara shuru karo.")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    gens = get_user_generations(uid)
    text = f"📊 <b>Your Stats</b>\n\n🔁 Total texts generated: <b>{gens}</b>"
    if update.message:
        await update.message.reply_text(text, parse_mode="HTML")
    else:
        await update.callback_query.edit_message_text(text, parse_mode="HTML")


async def handle_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    mode = query.data.replace("mode_", "")
    context.user_data["bot_mode"] = mode

    if mode == "font":
        keyboard = [
            [InlineKeyboardButton("𝐁𝐨𝐥𝐝", callback_data="f_bold"), InlineKeyboardButton("𝘐𝘵𝘢𝘭𝘪𝘤", callback_data="f_italic")],
            [InlineKeyboardButton("𝙼𝚘𝚗𝚘𝚜𝚙𝚊𝚌𝚎", callback_data="f_monospace"), InlineKeyboardButton("𝒮𝒸𝓇𝒾𝓅𝓉", callback_data="f_script")],
            [InlineKeyboardButton("Ⓒⓘⓡⓒⓛⓔⓓ", callback_data="f_circled"), InlineKeyboardButton("🅂🅀🅄🄰🅁🄴🄳", callback_data="f_squared")],
            [InlineKeyboardButton("sᴍᴀʟʟ ᴄᴀᴘ", callback_data="f_small_cap"), InlineKeyboardButton("ǝsɹǝʌǝᴚ", callback_data="f_reverse")],
            [InlineKeyboardButton("U̲n̲d̲e̲r̲l̲i̲n̲e̲", callback_data="f_underline"), InlineKeyboardButton("S̶t̶r̶i̶k̶e̶", callback_data="f_strike")],
            [InlineKeyboardButton("cRaZy cAsE", callback_data="f_crazy"), InlineKeyboardButton("Ｗｉｄｅ", callback_data="f_wide")],
            [InlineKeyboardButton("🔙 Back", callback_data="back_main")],
        ]
        await query.edit_message_text("🎨 Choose a Font Style:", reply_markup=InlineKeyboardMarkup(keyboard))
    else:
        context.user_data["step"] = "WAITING_TEXT"
        await query.edit_message_text("📝 Please send the text or word you want to repeat:\n\n(/cancel to stop)")


async def handle_font_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["selected_font"] = query.data.replace("f_", "")
    context.user_data["step"] = "WAITING_TEXT"
    await query.edit_message_text("✅ Font selected! Now send me the text you want to repeat:\n\n(/cancel to stop)")


async def preview_fonts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Naya feature: ek click me sabhi font styles ka sample dikhao."""
    query = update.callback_query
    await query.answer()
    sample = "Hello"
    lines = ["🔎 <b>Font Preview</b> (sample: Hello)\n"]
    for key in ["bold", "italic", "monospace", "script", "circled", "squared", "small_cap", "wide", "reverse", "underline", "strike", "crazy"]:
        lines.append(f"<code>{key}</code> → {convert_font(sample, key)}")
    text = "\n".join(lines)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_main")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)


async def back_to_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("⬇️ Main Menu — choose a feature:", reply_markup=main_menu_keyboard())


async def my_stats_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await stats_command(update, context)


async def help_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await help_command(update, context)


# ================= CORE PROCESSORS =================
async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not await check_user_access(user_id):
        return

    if "admin_action" in context.user_data and user_id == ADMIN_ID:
        await admin_text_handler(update, context)
    else:
        await process_user_input(update, context)


async def process_user_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    step = context.user_data.get("step")

    if step == "WAITING_TEXT":
        text = update.message.text
        if context.user_data.get("selected_font"):
            text = convert_font(text, context.user_data["selected_font"])

        context.user_data["text_to_repeat"] = text
        context.user_data["step"] = "WAITING_COUNT"
        await update.message.reply_text("🔢 How many times do you want to repeat it?\n(Send a number, e.g. 100)")

    elif step == "WAITING_COUNT":
        if not update.message.text.isdigit():
            await update.message.reply_text("❌ Please send a valid number only.")
            return

        count = int(update.message.text)
        max_limit = int(get_setting("max_limit"))
        if count < 1 or count > max_limit:
            await update.message.reply_text(f"⚠️ Max limit is {max_limit}. Please enter a number between 1 and {max_limit}.")
            return

        context.user_data["count"] = count
        context.user_data["step"] = "DONE_INPUT"

        keyboard = [
            [InlineKeyboardButton("❤️ Love Style", callback_data="style_love"), InlineKeyboardButton("😡 Angry Style", callback_data="style_angry")],
            [InlineKeyboardButton("🥺 Sad Style", callback_data="style_sad"), InlineKeyboardButton("❌ Plain (No Emoji)", callback_data="style_none")],
        ]
        await update.message.reply_text("🎭 Choose Emoji Style:", reply_markup=InlineKeyboardMarkup(keyboard))
    else:
        await update.message.reply_text("Please use /start to begin.")


async def handle_emoji_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["emoji_style"] = query.data.replace("style_", "")

    keyboard = [
        [InlineKeyboardButton("Dots + Number + % (.... 1 25%)", callback_data="end_both")],
        [InlineKeyboardButton("Dots + Only Number (.... 1)", callback_data="end_num")],
        [InlineKeyboardButton("Dots + Only % (.... 25%)", callback_data="end_perc")],
        [InlineKeyboardButton("None", callback_data="end_none")],
    ]
    await query.edit_message_text("🔚 Choose Ending Style:", reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_ending_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["end_style"] = query.data.replace("end_", "")

    keyboard = [
        [InlineKeyboardButton("📄 1. New Line", callback_data="fmt_newline")],
        [InlineKeyboardButton("➡️ 2. With Space", callback_data="fmt_space")],
        [InlineKeyboardButton("🧱 3. Direct (No Space)", callback_data="fmt_direct")],
    ]
    await query.edit_message_text("📑 Select Output Format:", reply_markup=InlineKeyboardMarkup(keyboard))


async def handle_format_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    text = context.user_data.get("text_to_repeat", "")
    count = context.user_data.get("count", 1)
    emoji_style = context.user_data.get("emoji_style", "none")
    end_style = context.user_data.get("end_style", "none")
    bot_mode = context.user_data.get("bot_mode", "normal")
    choice = query.data

    items = []
    for i in range(1, count + 1):
        line = text
        if emoji_style in EMOJI_SETS:
            line += f" {random.choice(EMOJI_SETS[emoji_style])}"

        percentage = int((i / count) * 100)
        if end_style == "both":
            line += f".... {i} {percentage}%"
        elif end_style == "num":
            line += f".... {i}"
        elif end_style == "perc":
            line += f".... {percentage}%"

        if bot_mode == "spoiler":
            line = f"<tg-spoiler>{html.escape(line)}</tg-spoiler>"

        items.append(line)

    if choice == "fmt_newline":
        result = "\n".join(items)
    elif choice == "fmt_space":
        result = " ".join(items)
    else:
        result = "".join(items)

    total_gens = int(get_setting("total_generates")) + 1
    update_setting("total_generates", total_gens)
    bump_user_generations(update.effective_user.id)

    MAX_LIMIT = 4000

    if bot_mode == "txt" or len(result) > MAX_LIMIT:
        if len(result) > MAX_LIMIT and bot_mode != "txt":
            await query.edit_message_text("⚠️ Text is too long for a single message (>4000 chars).\nAuto-converting to a TXT File to prevent spam... ⏳")
        else:
            await query.edit_message_text("Generating TXT File... ⏳")

        if bot_mode == "spoiler":
            result = result.replace("<tg-spoiler>", "").replace("</tg-spoiler>", "")
            result = html.unescape(result)

        file_bytes = io.BytesIO(result.encode("utf-8"))
        file_bytes.name = "Repeated_Text.txt"
        await query.message.reply_document(document=file_bytes, caption="📁 Here is your requested text file!")
    else:
        await query.edit_message_text(result, parse_mode="HTML" if bot_mode == "spoiler" else None)

    done_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 New Text", callback_data="back_main")]])
    await query.message.reply_text("Kuch aur generate karna hai?", reply_markup=done_keyboard)

    context.user_data.clear()


# ================= ADMIN PANEL =================
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    c.execute("SELECT COUNT(*) FROM users")
    total_users = c.fetchone()[0]
    m_mode = "🔴 OFF (Maint.)" if get_setting("maintenance") == "1" else "🟢 ON"
    limit = get_setting("max_limit")
    gens = get_setting("total_generates")

    stats = (f"👑 **Admin Dashboard**\n\n👥 Total Users: {total_users}\n🔁 Total Generates: {gens}\n"
             f"🛑 Bot Status: {m_mode}\n⚙️ Max Limit: {limit}")

    keyboard = [
        [InlineKeyboardButton("Toggle Maint. Mode", callback_data="adm_toggle_maint")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="adm_broadcast"), InlineKeyboardButton("⚙️ Set Limit", callback_data="adm_setlimit")],
        [InlineKeyboardButton("🚫 Ban User", callback_data="adm_ban"), InlineKeyboardButton("✅ Unban User", callback_data="adm_unban")],
    ]
    await update.message.reply_text(stats, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")


async def admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        return
    await query.answer()

    if query.data == "adm_toggle_maint":
        current = get_setting("maintenance")
        new_val = "1" if current == "0" else "0"
        update_setting("maintenance", new_val)
        await query.edit_message_text(f"✅ Maintenance mode is now {'ON' if new_val == '1' else 'OFF'}. /admin se wapas jao.")

    elif query.data == "adm_setlimit":
        context.user_data["admin_action"] = "set_limit"
        await query.edit_message_text("⚙️ Send the new max repeat limit (e.g., 10000):")

    elif query.data == "adm_broadcast":
        context.user_data["admin_action"] = "broadcast"
        await query.edit_message_text("📢 Send the message you want to broadcast to all users:")

    elif query.data == "adm_ban":
        context.user_data["admin_action"] = "ban"
        await query.edit_message_text("🚫 Send the Telegram User ID to BAN:")

    elif query.data == "adm_unban":
        context.user_data["admin_action"] = "unban"
        await query.edit_message_text("✅ Send the Telegram User ID to UNBAN:")


async def admin_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data["admin_action"]
    text = update.message.text

    if action == "set_limit":
        if text.isdigit():
            update_setting("max_limit", text)
            await update.message.reply_text(f"✅ Max limit updated to {text}.")
        else:
            await update.message.reply_text("❌ Invalid number.")

    elif action == "ban":
        if text.isdigit():
            c.execute("INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)", (int(text),))
            conn.commit()
            await update.message.reply_text(f"✅ User {text} banned.")
        else:
            await update.message.reply_text("❌ Invalid user ID.")

    elif action == "unban":
        if text.isdigit():
            c.execute("DELETE FROM banned_users WHERE user_id = ?", (int(text),))
            conn.commit()
            await update.message.reply_text(f"✅ User {text} unbanned.")
        else:
            await update.message.reply_text("❌ Invalid user ID.")

    elif action == "broadcast":
        c.execute("SELECT user_id FROM users")
        users = c.fetchall()
        sent = 0
        await update.message.reply_text(f"⏳ Broadcasting to {len(users)} users...")
        for user_row in users:
            try:
                await context.bot.send_message(chat_id=user_row[0], text=text)
                sent += 1
                await asyncio.sleep(0.05)  # flood-limit se bachne ke liye halka delay
            except Exception:
                pass
        await update.message.reply_text(f"✅ Broadcast complete. Sent to {sent} users.")

    context.user_data.pop("admin_action", None)


# ================= GLOBAL ERROR HANDLER =================
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception while handling an update:", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("⚠️ Something went wrong on the server side.\nPlease click /start to try again.")
    except Exception as e:
        logger.error(f"Error sending error message: {e}")


# ================= MAIN RUNNER =================
def main():
    keep_alive()  # Flask server start — Render port-bind + UptimeRobot ping ke liye

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("admin", admin_panel))

    app.add_handler(CallbackQueryHandler(admin_callbacks, pattern=r"^adm_"))
    app.add_handler(CallbackQueryHandler(handle_mode, pattern=r"^mode_"))
    app.add_handler(CallbackQueryHandler(handle_font_choice, pattern=r"^f_"))
    app.add_handler(CallbackQueryHandler(handle_emoji_choice, pattern=r"^style_"))
    app.add_handler(CallbackQueryHandler(handle_ending_choice, pattern=r"^end_"))
    app.add_handler(CallbackQueryHandler(handle_format_choice, pattern=r"^fmt_"))
    app.add_handler(CallbackQueryHandler(preview_fonts, pattern=r"^preview_fonts$"))
    app.add_handler(CallbackQueryHandler(back_to_main, pattern=r"^back_main$"))
    app.add_handler(CallbackQueryHandler(my_stats_btn, pattern=r"^my_stats$"))
    app.add_handler(CallbackQueryHandler(help_btn, pattern=r"^help_btn$"))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))

    app.add_error_handler(error_handler)

    print("🚀 Bot is running smoothly with Crash Protection + Keep-Alive Server!")
    app.run_polling()


if __name__ == "__main__":
    main()
