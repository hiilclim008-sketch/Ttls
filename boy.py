import logging
import os
import random
import io
import html
import sqlite3
import asyncio
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from threading import Thread

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, BadRequest, Forbidden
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
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID_RAW = os.environ.get("ADMIN_ID")
PORT = int(os.environ.get("PORT", 8080))
BOT_VERSION = "2.0"

if not BOT_TOKEN:
    raise SystemExit("❌ BOT_TOKEN environment variable set nahi hai!")
if not ADMIN_ID_RAW:
    raise SystemExit("❌ ADMIN_ID environment variable set nahi hai!")
try:
    OWNER_ID = int(ADMIN_ID_RAW)
except ValueError:
    raise SystemExit("❌ ADMIN_ID sirf number hona chahiye.")
# ===========================================================================

# ---------------- LOGGING (console + file, for live log viewer) ----------------
LOG_FILE = "bot.log"
handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2)
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[handler, logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# ================= KEEP-ALIVE WEB SERVER (Render + UptimeRobot) =================
flask_app = Flask(__name__)
START_TIME = datetime.utcnow()


@flask_app.route("/")
def home():
    return f"✅ Bot is alive! Uptime: {str(datetime.utcnow() - START_TIME).split('.')[0]}"


@flask_app.route("/ping")
def ping():
    return "pong", 200


def keep_alive():
    Thread(target=lambda: flask_app.run(host="0.0.0.0", port=PORT), daemon=True).start()


# ================= DATABASE =================
def init_db():
    connection = sqlite3.connect("bot_data.db", check_same_thread=False)
    cur = connection.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
        joined TEXT, last_active TEXT, is_shadow_banned INTEGER DEFAULT 0)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS banned_users (
        user_id INTEGER PRIMARY KEY, until TEXT, reason TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS admins (
        user_id INTEGER PRIMARY KEY, level TEXT, added_by INTEGER, added_on TEXT)""")
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("""CREATE TABLE IF NOT EXISTS user_stats (
        user_id INTEGER PRIMARY KEY, generations INTEGER DEFAULT 0, last_generation TEXT)""")
    cur.execute("CREATE TABLE IF NOT EXISTS mode_usage (mode TEXT PRIMARY KEY, count INTEGER DEFAULT 0)")
    cur.execute("""CREATE TABLE IF NOT EXISTS admin_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, action TEXT, detail TEXT, ts TEXT)""")
    cur.execute("CREATE TABLE IF NOT EXISTS custom_commands (command TEXT PRIMARY KEY, response TEXT)")
    cur.execute("""CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, content_type TEXT, content TEXT,
        target TEXT, send_at TEXT, pin INTEGER DEFAULT 0, sent INTEGER DEFAULT 0)""")

    defaults = {
        "maintenance": "0", "max_limit": "5000", "total_generates": "0",
        "cooldown_seconds": "0", "welcome_text": "👋 Welcome, {name}!\n\n✨ Main Advanced Text Repeater Bot hoon.\nNiche menu se koi bhi feature mode select karo aur shuru karo 🚀",
        "force_join_channel": "", "kill_switch": "0", "autobackup": "0",
        "feature_normal": "1", "feature_font": "1", "feature_spoiler": "1", "feature_txt": "1",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    cur.execute("INSERT OR IGNORE INTO admins (user_id, level, added_by, added_on) VALUES (?, 'owner', ?, ?)",
                (OWNER_ID, OWNER_ID, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
    connection.commit()
    return connection


conn = init_db()
c = conn.cursor()


def get_setting(key):
    c.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = c.fetchone()
    return row[0] if row else None


def update_setting(key, value):
    c.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=?",
              (key, str(value), str(value)))
    conn.commit()


def log_admin_action(admin_id, action, detail=""):
    c.execute("INSERT INTO admin_logs (admin_id, action, detail, ts) VALUES (?, ?, ?, ?)",
              (admin_id, action, detail, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()


def is_admin(user_id):
    c.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    return c.fetchone() is not None


def is_owner(user_id):
    return user_id == OWNER_ID


def touch_user(user):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    c.execute("SELECT user_id FROM users WHERE user_id = ?", (user.id,))
    is_new = c.fetchone() is None
    c.execute("""INSERT INTO users (user_id, username, first_name, joined, last_active)
                 VALUES (?, ?, ?, ?, ?)
                 ON CONFLICT(user_id) DO UPDATE SET username=?, first_name=?, last_active=?""",
              (user.id, user.username or "", user.first_name or "User", now, now,
               user.username or "", user.first_name or "User", now))
    conn.commit()
    return is_new


def bump_user_generations(user_id, mode):
    c.execute("INSERT INTO user_stats (user_id, generations, last_generation) VALUES (?, 1, ?) "
              "ON CONFLICT(user_id) DO UPDATE SET generations = generations + 1, last_generation = ?",
              (user_id, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
    c.execute("INSERT INTO mode_usage (mode, count) VALUES (?, 1) ON CONFLICT(mode) DO UPDATE SET count = count + 1", (mode,))
    conn.commit()


def get_user_generations(user_id):
    c.execute("SELECT generations FROM user_stats WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    return row[0] if row else 0


# ---------------- Ban / access (with lazy temp-ban expiry) ----------------
async def check_user_access(user_id):
    c.execute("SELECT until FROM banned_users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        return True
    until = row[0]
    if until and datetime.strptime(until, "%Y-%m-%d %H:%M:%S") <= datetime.utcnow():
        c.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
        conn.commit()
        return True
    return False


# ---------------- Flood protection (in-memory) ----------------
FLOOD_TRACKER = {}
FLOOD_LIMIT = 6        # messages
FLOOD_WINDOW = 4       # seconds
FLOOD_COOLDOWN_MIN = 5


async def flood_check(user_id, context):
    now = time.time()
    hits = [t for t in FLOOD_TRACKER.get(user_id, []) if now - t < FLOOD_WINDOW]
    hits.append(now)
    FLOOD_TRACKER[user_id] = hits
    if len(hits) > FLOOD_LIMIT and not is_admin(user_id):
        until = (datetime.utcnow() + timedelta(minutes=FLOOD_COOLDOWN_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT OR REPLACE INTO banned_users (user_id, until, reason) VALUES (?, ?, ?)",
                  (user_id, until, "auto-flood-protection"))
        conn.commit()
        FLOOD_TRACKER[user_id] = []
        for admin_id in _all_admin_ids():
            try:
                await context.bot.send_message(admin_id, f"🛡️ Flood detected from user {user_id} — {FLOOD_COOLDOWN_MIN} min auto-cooldown applied.")
            except Exception:
                pass
        return False
    return True


def _all_admin_ids():
    c.execute("SELECT user_id FROM admins")
    return [r[0] for r in c.fetchall()]


# ================= FONT / STYLE LOGIC (unchanged core feature) =================
EMOJI_SETS = {
    "love": ["❤️", "💖", "💕", "💘", "💓", "💗", "💞", "🌹", "😍", "🥰"],
    "angry": ["😡", "🤬", "👿", "💢", "😤", "🔥", "⚡"],
    "sad": ["🥺", "😭", "💔", "😢", "🌧️", "😞", "😿"],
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
        return text.translate(str.maketrans(std, fonts[font_type]))
    elif font_type == "reverse":
        return text[::-1]
    elif font_type == "underline":
        return "".join(ch + "\u0332" for ch in text)
    elif font_type == "strike":
        return "".join(ch + "\u0336" for ch in text)
    elif font_type == "crazy":
        return "".join(ch.upper() if i % 2 == 0 else ch.lower() for i, ch in enumerate(text))
    return text


def main_menu_keyboard():
    rows = []
    if get_setting("feature_normal") == "1":
        rows.append([InlineKeyboardButton("⚡ Normal Repeat Mode", callback_data="mode_normal")])
    if get_setting("feature_font") == "1":
        rows.append([InlineKeyboardButton("✨ Stylish Fonts Mode", callback_data="mode_font")])
    if get_setting("feature_spoiler") == "1":
        rows.append([InlineKeyboardButton("🫣 Spoiler Mode", callback_data="mode_spoiler")])
    if get_setting("feature_txt") == "1":
        rows.append([InlineKeyboardButton("📄 Export to TXT File", callback_data="mode_txt")])
    rows.append([InlineKeyboardButton("🔎 Preview All Fonts", callback_data="preview_fonts")])
    rows.append([InlineKeyboardButton("📊 My Stats", callback_data="my_stats"),
                 InlineKeyboardButton("❓ Help", callback_data="help_btn")])
    return InlineKeyboardMarkup(rows)


async def typing_welcome(update: Update, full_text: str, keyboard):
    msg = await update.message.reply_text("✍️")
    step = max(1, len(full_text) // 25)
    for i in range(0, len(full_text), step):
        try:
            await msg.edit_text(full_text[: i + step] + " ▌")
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except BadRequest:
            pass
        await asyncio.sleep(0.05)
    try:
        await msg.edit_text(full_text, reply_markup=keyboard)
    except BadRequest:
        await update.message.reply_text(full_text, reply_markup=keyboard)


# ================= USER COMMAND HANDLERS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if get_setting("kill_switch") == "1" and not is_admin(user.id):
        return
    if not await check_user_access(user.id):
        return
    if get_setting("maintenance") == "1" and not is_admin(user.id):
        await update.message.reply_text("🛠️ Bot is currently under maintenance. Please try again later!")
        return

    force_channel = get_setting("force_join_channel")
    if force_channel:
        try:
            member = await context.bot.get_chat_member(force_channel, user.id)
            if member.status in ("left", "kicked"):
                raise ValueError
        except Exception:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("📢 Join Channel", url=f"https://t.me/{force_channel.lstrip('@')}")],
                [InlineKeyboardButton("✅ I Joined", callback_data="check_join")],
            ])
            await update.message.reply_text("⚠️ Pehle hamara channel join karo, fir /start karo:", reply_markup=kb)
            return

    is_new = touch_user(user)
    context.user_data.clear()

    if is_new:
        c.execute("SELECT COUNT(*) FROM users")
        total = c.fetchone()[0]
        for admin_id in _all_admin_ids():
            try:
                uname = f"@{user.username}" if user.username else "(no username)"
                await context.bot.send_message(
                    admin_id,
                    f"🆕 <b>New User!</b>\n👤 {html.escape(user.first_name or '')} {uname}\n🆔 <code>{user.id}</code>\n👥 Total users now: {total}",
                    parse_mode="HTML",
                )
            except Exception:
                pass

    name = html.escape(user.first_name or "Friend")
    welcome_text = get_setting("welcome_text").replace("{name}", name)
    await typing_welcome(update, welcome_text, main_menu_keyboard())


async def check_join_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    force_channel = get_setting("force_join_channel")
    try:
        member = await context.bot.get_chat_member(force_channel, query.from_user.id)
        if member.status in ("left", "kicked"):
            await query.answer("❌ Abhi bhi join nahi kiya!", show_alert=True)
            return
    except Exception:
        await query.answer("❌ Verify nahi ho paya, phir try karo.", show_alert=True)
        return
    touch_user(query.from_user)
    name = html.escape(query.from_user.first_name or "Friend")
    welcome_text = get_setting("welcome_text").replace("{name}", name)
    await query.message.edit_text(welcome_text, reply_markup=main_menu_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = ("📖 <b>How to use:</b>\n\n1️⃣ /start karo aur mode choose karo\n2️⃣ Text bhejo\n"
            "3️⃣ Repeat count bhejo\n4️⃣ Emoji + ending style choose karo\n5️⃣ Result milega\n\n"
            "Commands: /start /help /cancel /stats")
    if update.message:
        await update.message.reply_text(text, parse_mode="HTML")
    else:
        await update.callback_query.edit_message_text(text, parse_mode="HTML")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Process cancel ho gaya. /start se dobara shuru karo.")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = f"📊 <b>Your Stats</b>\n\n🔁 Total texts generated: <b>{get_user_generations(uid)}</b>"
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
        await query.edit_message_text("📝 Send the text or word you want to repeat:\n\n(/cancel to stop)")


async def handle_font_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["selected_font"] = query.data.replace("f_", "")
    context.user_data["step"] = "WAITING_TEXT"
    await query.edit_message_text("✅ Font selected! Send the text you want to repeat:\n\n(/cancel to stop)")


async def preview_fonts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    sample = "Hello"
    lines = ["🔎 <b>Font Preview</b> (sample: Hello)\n"]
    for key in ["bold", "italic", "monospace", "script", "circled", "squared", "small_cap", "wide", "reverse", "underline", "strike", "crazy"]:
        lines.append(f"<code>{key}</code> → {convert_font(sample, key)}")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_main")]])
    await query.edit_message_text("\n".join(lines), parse_mode="HTML", reply_markup=keyboard)


async def back_to_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.clear()
    await query.edit_message_text("⬇️ Main Menu — choose a feature:", reply_markup=main_menu_keyboard())


async def my_stats_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await stats_command(update, context)


async def help_btn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await help_command(update, context)


# ================= CORE TEXT PROCESSING =================
async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if get_setting("kill_switch") == "1" and not is_admin(user_id):
        return
    if not await check_user_access(user_id):
        return
    if not await flood_check(user_id, context):
        return
    touch_user(update.effective_user)

    if "admin_step" in context.user_data and is_admin(user_id):
        await admin_text_handler(update, context)
        return

    if "step" in context.user_data:
        await process_user_input(update, context)
        return

    text = update.message.text or ""
    if text.startswith("/"):
        cmd = text.split()[0][1:].split("@")[0]
        c.execute("SELECT response FROM custom_commands WHERE command = ?", (cmd,))
        row = c.fetchone()
        if row:
            await update.message.reply_text(row[0])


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
            await update.message.reply_text(f"⚠️ Max limit is {max_limit}.")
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

    update_setting("total_generates", int(get_setting("total_generates")) + 1)
    bump_user_generations(update.effective_user.id, bot_mode)

    MAX_LIMIT = 4000
    if bot_mode == "txt" or len(result) > MAX_LIMIT:
        if len(result) > MAX_LIMIT and bot_mode != "txt":
            await query.edit_message_text("⚠️ Too long — auto-converting to TXT file... ⏳")
        else:
            await query.edit_message_text("Generating TXT File... ⏳")
        if bot_mode == "spoiler":
            result = html.unescape(result.replace("<tg-spoiler>", "").replace("</tg-spoiler>", ""))
        file_bytes = io.BytesIO(result.encode("utf-8"))
        file_bytes.name = "Repeated_Text.txt"
        await query.message.reply_document(document=file_bytes, caption="📁 Here is your requested text file!")
    else:
        await query.edit_message_text(result, parse_mode="HTML" if bot_mode == "spoiler" else None)

    done_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 New Text", callback_data="back_main")]])
    await query.message.reply_text("Kuch aur generate karna hai?", reply_markup=done_keyboard)
    context.user_data.clear()


# ================= ADMIN PANEL — MAIN MENU =================
def admin_main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Dashboard", callback_data="adm_dashboard")],
        [InlineKeyboardButton("👥 Users", callback_data="adm_users"), InlineKeyboardButton("📢 Broadcast", callback_data="adm_bcast")],
        [InlineKeyboardButton("📈 Analytics", callback_data="adm_analytics"), InlineKeyboardButton("⚙️ Settings", callback_data="adm_settings")],
        [InlineKeyboardButton("🛡️ Security", callback_data="adm_security"), InlineKeyboardButton("🗄️ Data/Backup", callback_data="adm_data")],
        [InlineKeyboardButton("🔄 Bot Control", callback_data="adm_control")],
    ])


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("👑 <b>Admin Panel</b>\n\nChoose a section:", parse_mode="HTML", reply_markup=admin_main_keyboard())


async def adm_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.pop("admin_step", None)
    await query.edit_message_text("👑 <b>Admin Panel</b>\n\nChoose a section:", parse_mode="HTML", reply_markup=admin_main_keyboard())


# ---------- Dashboard ----------
async def adm_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT COUNT(*) FROM users")
    total = c.fetchone()[0]
    today = datetime.utcnow().strftime("%Y-%m-%d")
    week = (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    month = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("SELECT COUNT(*) FROM users WHERE joined LIKE ?", (today + "%",))
    new_today = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM users WHERE joined >= ?", (week,))
    new_week = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM users WHERE joined >= ?", (month,))
    new_month = c.fetchone()[0]
    day_ago = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("SELECT COUNT(*) FROM users WHERE last_active >= ?", (day_ago,))
    active_24h = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM banned_users")
    banned_count = c.fetchone()[0]
    gens = get_setting("total_generates")
    m_mode = "🔴 Maintenance ON" if get_setting("maintenance") == "1" else "🟢 Live"
    kill = "☠️ KILLED" if get_setting("kill_switch") == "1" else "✅ Running"

    text = (
        f"📊 <b>Admin Dashboard</b>\n\n"
        f"👥 Total users: <b>{total}</b>\n"
        f"🆕 New: today <b>{new_today}</b> | 7d <b>{new_week}</b> | 30d <b>{new_month}</b>\n"
        f"🟢 Active (24h): <b>{active_24h}</b>\n"
        f"🔁 Total generations: <b>{gens}</b>\n"
        f"🚫 Banned users: <b>{banned_count}</b>\n"
        f"🛑 Status: {m_mode}\n"
        f"⚡ Kill-switch: {kill}\n"
        f"⏱️ Bot uptime: {str(datetime.utcnow() - START_TIME).split('.')[0]}"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_back")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


# ---------- Users ----------
async def adm_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Full User List (file)", callback_data="u_list")],
        [InlineKeyboardButton("🔎 Search User", callback_data="u_search")],
        [InlineKeyboardButton("🏆 Top 10 Active", callback_data="u_leaderboard")],
        [InlineKeyboardButton("🟢 Active (24h) List", callback_data="u_active")],
        [InlineKeyboardButton("🚫 Ban", callback_data="u_ban"), InlineKeyboardButton("✅ Unban", callback_data="u_unban")],
        [InlineKeyboardButton("🚫 Bulk Ban", callback_data="u_bulkban")],
        [InlineKeyboardButton("👻 Shadow Ban", callback_data="u_shadow"), InlineKeyboardButton("👻 Un-shadow", callback_data="u_unshadow")],
        [InlineKeyboardButton("🔙 Back", callback_data="adm_back")],
    ])
    await query.edit_message_text("👥 <b>User Management</b>", parse_mode="HTML", reply_markup=kb)


async def u_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT user_id, username, first_name, joined FROM users ORDER BY joined DESC")
    rows = c.fetchall()
    lines = ["ID | Username | Name | Joined"]
    for uid, uname, fname, joined in rows:
        lines.append(f"{uid} | @{uname or '-'} | {fname} | {joined}")
    data = "\n".join(lines)
    file_bytes = io.BytesIO(data.encode("utf-8"))
    file_bytes.name = "all_users.txt"
    await query.message.reply_document(document=file_bytes, caption=f"📋 Total {len(rows)} users.")


async def u_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("""SELECT u.user_id, u.first_name, u.username, s.generations FROM user_stats s
                 JOIN users u ON u.user_id = s.user_id ORDER BY s.generations DESC LIMIT 10""")
    rows = c.fetchall()
    lines = ["🏆 <b>Top 10 Most Active Users</b>\n"]
    for i, (uid, fname, uname, gens) in enumerate(rows, 1):
        lines.append(f"{i}. {html.escape(fname)} (@{uname or '-'}) — {gens} generations")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_users")]])
    await query.edit_message_text("\n".join(lines) or "No data yet.", parse_mode="HTML", reply_markup=kb)


async def u_active(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    day_ago = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("SELECT user_id, first_name, username FROM users WHERE last_active >= ? ORDER BY last_active DESC LIMIT 50", (day_ago,))
    rows = c.fetchall()
    lines = [f"🟢 <b>Active in last 24h ({len(rows)})</b>\n"]
    for uid, fname, uname in rows:
        lines.append(f"<code>{uid}</code> — {html.escape(fname)} (@{uname or '-'})")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_users")]])
    await query.edit_message_text("\n".join(lines)[:4000] or "No active users.", parse_mode="HTML", reply_markup=kb)


async def u_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data
    prompts = {
        "u_search": "🔎 Send the User ID or @username to search:",
        "u_ban": "🚫 Send: <code>user_id</code> or <code>user_id days</code> (e.g. <code>12345 7</code> for 7-day ban):",
        "u_unban": "✅ Send the User ID to unban:",
        "u_bulkban": "🚫 Send comma-separated User IDs to ban (e.g. <code>111,222,333</code>):",
        "u_shadow": "👻 Send the User ID to shadow-ban:",
        "u_unshadow": "👻 Send the User ID to remove shadow-ban:",
    }
    context.user_data["admin_step"] = action
    await query.edit_message_text(prompts[action], parse_mode="HTML")


# ---------- Broadcast ----------
async def adm_bcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ New Broadcast (text/photo/video/doc)", callback_data="b_new")],
        [InlineKeyboardButton("🔙 Back", callback_data="adm_back")],
    ])
    await query.edit_message_text("📢 <b>Broadcast</b>\n\nSend any text, photo, video or document in the next step — it'll be forwarded to users.", parse_mode="HTML", reply_markup=kb)


async def b_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["admin_step"] = "b_await_content"
    await query.edit_message_text("✍️ Send the message (text/photo/video/document) you want to broadcast:")


async def admin_broadcast_target_menu(update, context, is_message=False):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📣 All Users", callback_data="bt_all"), InlineKeyboardButton("🟢 Active Only", callback_data="bt_active")],
        [InlineKeyboardButton("🆕 New (7d)", callback_data="bt_new"), InlineKeyboardButton("📌 Pin after send", callback_data="bt_pin_toggle")],
        [InlineKeyboardButton("✅ Confirm & Send", callback_data="bt_confirm")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_bcast")],
    ])
    text = "🎯 Choose target audience, then Confirm & Send:\n(Pin toggle: " + ("ON" if context.user_data.get("bcast_pin") else "OFF") + ")"
    if is_message:
        await update.message.reply_text(text, reply_markup=kb)
    else:
        await update.callback_query.edit_message_text(text, reply_markup=kb)


async def bt_set_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "bt_pin_toggle":
        context.user_data["bcast_pin"] = not context.user_data.get("bcast_pin", False)
        await admin_broadcast_target_menu(update, context)
        return
    context.user_data["bcast_target"] = query.data.replace("bt_", "")
    await query.answer(f"Target set: {context.user_data['bcast_target']}")
    await admin_broadcast_target_menu(update, context)


def _target_user_ids(target):
    if target == "active":
        day_ago = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("SELECT user_id FROM users WHERE last_active >= ? AND is_shadow_banned = 0", (day_ago,))
    elif target == "new":
        week = (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("SELECT user_id FROM users WHERE joined >= ?", (week,))
    else:
        c.execute("SELECT user_id FROM users")
    return [r[0] for r in c.fetchall()]


async def bt_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    content = context.user_data.get("bcast_content")
    if not content:
        await query.edit_message_text("❌ Koi content nahi mila, dobara shuru karo.")
        return
    target = context.user_data.get("bcast_target", "all")
    ids = _target_user_ids(target)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"✅ Yes, send to {len(ids)} users", callback_data="bt_send_final")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_bcast")],
    ])
    await query.edit_message_text(f"⚠️ Confirm: broadcast to <b>{len(ids)}</b> users (<b>{target}</b>)?", parse_mode="HTML", reply_markup=kb)


async def bt_send_final(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    content = context.user_data.get("bcast_content")
    target = context.user_data.get("bcast_target", "all")
    pin = context.user_data.get("bcast_pin", False)
    ids = _target_user_ids(target)
    await query.edit_message_text(f"⏳ Sending to {len(ids)} users... 0/{len(ids)}")

    sent, failed = 0, 0
    ctype, cid, ctext = content["type"], content.get("file_id"), content.get("text", "")
    for idx, uid in enumerate(ids, 1):
        try:
            if ctype == "text":
                msg = await context.bot.send_message(uid, ctext)
            elif ctype == "photo":
                msg = await context.bot.send_photo(uid, cid, caption=ctext)
            elif ctype == "video":
                msg = await context.bot.send_video(uid, cid, caption=ctext)
            elif ctype == "document":
                msg = await context.bot.send_document(uid, cid, caption=ctext)
            else:
                continue
            if pin:
                try:
                    await context.bot.pin_chat_message(uid, msg.message_id)
                except Exception:
                    pass
            sent += 1
        except Forbidden:
            c.execute("DELETE FROM users WHERE user_id = ?", (uid,))
            conn.commit()
            failed += 1
        except Exception:
            failed += 1
        if idx % 25 == 0:
            try:
                await query.edit_message_text(f"⏳ Sending... {idx}/{len(ids)} (✅{sent} ❌{failed})")
            except Exception:
                pass
        await asyncio.sleep(0.05)

    log_admin_action(update.effective_user.id, "broadcast", f"target={target} sent={sent} failed={failed}")
    await query.edit_message_text(f"✅ Broadcast complete!\nSent: {sent} | Failed/removed: {failed}")
    context.user_data.pop("bcast_content", None)
    context.user_data.pop("bcast_target", None)
    context.user_data.pop("bcast_pin", None)


# ---------- Analytics ----------
async def adm_analytics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT mode, count FROM mode_usage ORDER BY count DESC")
    modes = c.fetchall()
    mode_lines = "\n".join(f"  • {m}: {cnt}" for m, cnt in modes) or "  (no data yet)"

    c.execute("SELECT COUNT(*) FROM users")
    total = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM user_stats WHERE generations > 1")
    retained = c.fetchone()[0]
    retention = f"{(retained/total*100):.1f}%" if total else "0%"

    c.execute("SELECT last_active FROM users WHERE last_active IS NOT NULL")
    hours = [int(r[0][11:13]) for r in c.fetchall() if r[0]]
    peak_hour = max(set(hours), key=hours.count) if hours else "N/A"

    text = (
        f"📈 <b>Analytics</b>\n\n"
        f"🎛️ Mode usage:\n{mode_lines}\n\n"
        f"🔁 Retention (used >1 time): <b>{retention}</b>\n"
        f"⏰ Peak usage hour (UTC): <b>{peak_hour}:00</b>"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_back")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


# ---------- Settings ----------
async def adm_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    maint = "🔴 ON" if get_setting("maintenance") == "1" else "🟢 OFF"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🛑 Maintenance: {maint}", callback_data="s_toggle_maint")],
        [InlineKeyboardButton("⚙️ Set Max Limit", callback_data="s_setlimit"), InlineKeyboardButton("⏱️ Set Cooldown", callback_data="s_setcooldown")],
        [InlineKeyboardButton("✏️ Edit Welcome Msg", callback_data="s_welcome")],
        [InlineKeyboardButton("📢 Force-Join Channel", callback_data="s_forcejoin")],
        [InlineKeyboardButton("➕ Add Custom Cmd", callback_data="s_addcmd"), InlineKeyboardButton("➖ Remove Custom Cmd", callback_data="s_delcmd")],
        [InlineKeyboardButton("📋 List Custom Cmds", callback_data="s_listcmd")],
        [InlineKeyboardButton("🔙 Back", callback_data="adm_back")],
    ])
    await query.edit_message_text("⚙️ <b>Settings</b>", parse_mode="HTML", reply_markup=kb)


async def s_toggle_maint(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    new_val = "0" if get_setting("maintenance") == "1" else "1"
    update_setting("maintenance", new_val)
    log_admin_action(update.effective_user.id, "toggle_maintenance", new_val)
    await adm_settings(update, context)


async def s_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    prompts = {
        "s_setlimit": "⚙️ Send new max repeat limit (number):",
        "s_setcooldown": "⏱️ Send cooldown in seconds (0 = off):",
        "s_welcome": "✏️ Send new welcome message. Use <code>{name}</code> where the user's name should appear:",
        "s_forcejoin": "📢 Send channel username (e.g. @mychannel) or send <code>off</code> to disable:",
        "s_addcmd": "➕ Send as: <code>commandname | response text</code>",
        "s_delcmd": "➖ Send the command name to remove (without /):",
    }
    context.user_data["admin_step"] = query.data
    await query.edit_message_text(prompts[query.data], parse_mode="HTML")


async def s_listcmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT command, response FROM custom_commands")
    rows = c.fetchall()
    text = "📋 <b>Custom Commands</b>\n\n" + ("\n".join(f"/{cmd} → {resp[:40]}" for cmd, resp in rows) or "(none yet)")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_settings")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


# ---------- Security ----------
async def adm_security(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    is_owner_user = is_owner(update.effective_user.id)
    rows = [
        [InlineKeyboardButton("📜 View Recent Logs", callback_data="sec_logs")],
        [InlineKeyboardButton("👥 List Admins", callback_data="sec_listadmins")],
    ]
    if is_owner_user:
        rows.append([InlineKeyboardButton("➕ Add Admin", callback_data="sec_addadmin"), InlineKeyboardButton("➖ Remove Admin", callback_data="sec_removeadmin")])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_back")])
    await query.edit_message_text("🛡️ <b>Security</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def sec_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT admin_id, action, detail, ts FROM admin_logs ORDER BY id DESC LIMIT 20")
    rows = c.fetchall()
    lines = [f"[{ts}] {aid} → {action} {detail}" for aid, action, detail, ts in rows]
    text = "📜 <b>Last 20 Admin Actions</b>\n\n" + ("\n".join(lines) or "(no logs yet)")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_security")]])
    await query.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=kb)


async def sec_listadmins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("SELECT user_id, level FROM admins")
    rows = c.fetchall()
    text = "👥 <b>Admins</b>\n\n" + "\n".join(f"<code>{uid}</code> — {lvl}" for uid, lvl in rows)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_security")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


async def sec_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_owner(update.effective_user.id):
        await query.answer("⛔ Sirf owner kar sakta hai.", show_alert=True)
        return
    await query.answer()
    prompts = {"sec_addadmin": "➕ Send the User ID to make admin:", "sec_removeadmin": "➖ Send the User ID to remove from admins:"}
    context.user_data["admin_step"] = query.data
    await query.edit_message_text(prompts[query.data])


# ---------- Data / Backup ----------
async def adm_data(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    auto = "🟢 ON" if get_setting("autobackup") == "1" else "🔴 OFF"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💾 Backup Now", callback_data="d_backup")],
        [InlineKeyboardButton(f"🔁 Auto-Backup: {auto}", callback_data="d_toggleauto")],
        [InlineKeyboardButton("🗑️ Reset Stats", callback_data="d_resetstats")],
        [InlineKeyboardButton("🔙 Back", callback_data="adm_back")],
    ])
    await query.edit_message_text("🗄️ <b>Data & Backup</b>\n\nRestore: koi bhi .db file admin ko bhejo, bot reply me use kar lega.", parse_mode="HTML", reply_markup=kb)


async def d_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    conn.commit()
    await query.message.reply_document(document=open("bot_data.db", "rb"), caption=f"💾 Backup — {datetime.utcnow().strftime('%Y-%m-%d %H:%M')} UTC")


async def d_toggleauto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    update_setting("autobackup", "0" if get_setting("autobackup") == "1" else "1")
    await adm_data(update, context)


async def d_resetstats_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, reset everything", callback_data="d_resetstats_go")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_data")],
    ])
    await query.edit_message_text("⚠️ Ye saare generation stats 0 kar dega. Pakka?", reply_markup=kb)


async def d_resetstats_go(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    c.execute("DELETE FROM user_stats")
    c.execute("DELETE FROM mode_usage")
    update_setting("total_generates", "0")
    conn.commit()
    log_admin_action(update.effective_user.id, "reset_stats")
    await query.edit_message_text("✅ Stats reset ho gaye.")


async def restore_db_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    doc = update.message.document
    if not doc or not doc.file_name.endswith(".db"):
        return
    context.user_data["pending_restore_file_id"] = doc.file_id
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, restore this backup", callback_data="d_restore_go")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_data")],
    ])
    await update.message.reply_text("⚠️ Ye current database ko overwrite kar dega. Pakka restore karna hai?", reply_markup=kb)


async def d_restore_go(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    file_id = context.user_data.get("pending_restore_file_id")
    if not file_id:
        await query.edit_message_text("❌ Koi backup file nahi mili.")
        return
    f = await context.bot.get_file(file_id)
    await f.download_to_drive("bot_data.db")
    log_admin_action(update.effective_user.id, "restore_db")
    await query.edit_message_text("✅ Database restore ho gaya. Bot ko restart karo (Bot Control → Restart) taaki changes load hon.")


# ---------- Bot Control ----------
async def adm_control(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kill = "☠️ ON" if get_setting("kill_switch") == "1" else "✅ OFF"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("ℹ️ Bot Info", callback_data="ctl_info"), InlineKeyboardButton("📜 Live Logs", callback_data="ctl_logs")],
        [InlineKeyboardButton("🧩 Feature Toggles", callback_data="ctl_features")],
        [InlineKeyboardButton(f"☠️ Kill-Switch: {kill}", callback_data="ctl_kill")],
        [InlineKeyboardButton("♻️ Restart Bot", callback_data="ctl_restart")],
        [InlineKeyboardButton("🔙 Back", callback_data="adm_back")],
    ])
    await query.edit_message_text("🔄 <b>Bot Control</b>", parse_mode="HTML", reply_markup=kb)


async def ctl_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    text = (f"ℹ️ <b>Bot Info</b>\n\nVersion: {BOT_VERSION}\nUptime: {str(datetime.utcnow()-START_TIME).split('.')[0]}\n"
            f"Started: {START_TIME.strftime('%Y-%m-%d %H:%M UTC')}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_control")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


async def ctl_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        with open(LOG_FILE, "r", errors="ignore") as f:
            lines = f.readlines()[-25:]
        text = "📜 <b>Last 25 Log Lines</b>\n\n<code>" + html.escape("".join(lines))[-3500:] + "</code>"
    except FileNotFoundError:
        text = "📜 No logs yet."
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_control")]])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


async def ctl_features(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    feats = ["feature_normal", "feature_font", "feature_spoiler", "feature_txt"]
    labels = {"feature_normal": "⚡ Normal Mode", "feature_font": "✨ Font Mode", "feature_spoiler": "🫣 Spoiler Mode", "feature_txt": "📄 TXT Mode"}
    rows = []
    for f in feats:
        state = "🟢" if get_setting(f) == "1" else "🔴"
        rows.append([InlineKeyboardButton(f"{state} {labels[f]}", callback_data=f"tf_{f}")])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_control")])
    await query.edit_message_text("🧩 <b>Feature Toggles</b>\n\nTap to enable/disable:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def toggle_feature(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    key = query.data.replace("tf_", "")
    update_setting(key, "0" if get_setting(key) == "1" else "1")
    await ctl_features(update, context)


async def ctl_kill_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_owner(update.effective_user.id):
        await query.answer("⛔ Sirf owner kar sakta hai.", show_alert=True)
        return
    await query.answer()
    turning_on = get_setting("kill_switch") != "1"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm", callback_data="ctl_kill_go")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_control")],
    ])
    msg = "☠️ Ye TURN ON karega — sab users ke liye bot turant band ho jayega (sirf admin kaam karega)." if turning_on else "✅ Kill-switch OFF karna hai?"
    await query.edit_message_text(msg, reply_markup=kb)


async def ctl_kill_go(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    new_val = "0" if get_setting("kill_switch") == "1" else "1"
    update_setting("kill_switch", new_val)
    log_admin_action(update.effective_user.id, "kill_switch", new_val)
    await adm_control(update, context)


async def ctl_restart_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, restart", callback_data="ctl_restart_go")],
        [InlineKeyboardButton("❌ Cancel", callback_data="adm_control")],
    ])
    await query.edit_message_text("♻️ Bot process restart ho jayega (host ispe depend karta hai). Pakka?", reply_markup=kb)


async def ctl_restart_go(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    log_admin_action(update.effective_user.id, "restart")
    await query.edit_message_text("♻️ Restarting...")
    conn.commit()
    os.execv(sys.executable, [sys.executable] + sys.argv)


# ================= ADMIN TEXT-STEP HANDLER =================
async def admin_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    step = context.user_data.get("admin_step")
    text = update.message.text or ""
    admin_id = update.effective_user.id

    if step == "u_search":
        query_text = text.strip().lstrip("@")
        if query_text.isdigit():
            c.execute("SELECT user_id, username, first_name, joined, last_active, is_shadow_banned FROM users WHERE user_id = ?", (int(query_text),))
        else:
            c.execute("SELECT user_id, username, first_name, joined, last_active, is_shadow_banned FROM users WHERE username = ?", (query_text,))
        row = c.fetchone()
        if not row:
            await update.message.reply_text("❌ User nahi mila.")
        else:
            uid, uname, fname, joined, last_active, shadow = row
            banned = not await check_user_access(uid)
            gens = get_user_generations(uid)
            await update.message.reply_text(
                f"👤 <b>{html.escape(fname)}</b> (@{uname or '-'})\n🆔 <code>{uid}</code>\n📅 Joined: {joined}\n"
                f"🕐 Last active: {last_active}\n🔁 Generations: {gens}\n🚫 Banned: {'Yes' if banned else 'No'}\n👻 Shadow: {'Yes' if shadow else 'No'}",
                parse_mode="HTML")

    elif step == "u_ban":
        parts = text.split()
        if parts and parts[0].isdigit():
            uid = int(parts[0])
            until = None
            if len(parts) > 1 and parts[1].isdigit():
                until = (datetime.utcnow() + timedelta(days=int(parts[1]))).strftime("%Y-%m-%d %H:%M:%S")
            c.execute("INSERT OR REPLACE INTO banned_users (user_id, until, reason) VALUES (?, ?, ?)", (uid, until, "manual"))
            conn.commit()
            log_admin_action(admin_id, "ban", f"{uid} until={until}")
            await update.message.reply_text(f"✅ User {uid} banned" + (f" until {until}" if until else " permanently") + ".")
        else:
            await update.message.reply_text("❌ Invalid format.")

    elif step == "u_unban":
        if text.strip().isdigit():
            c.execute("DELETE FROM banned_users WHERE user_id = ?", (int(text.strip()),))
            conn.commit()
            log_admin_action(admin_id, "unban", text.strip())
            await update.message.reply_text(f"✅ User {text.strip()} unbanned.")

    elif step == "u_bulkban":
        ids = [x.strip() for x in text.split(",") if x.strip().isdigit()]
        for uid in ids:
            c.execute("INSERT OR REPLACE INTO banned_users (user_id, until, reason) VALUES (?, NULL, 'bulk')", (int(uid),))
        conn.commit()
        log_admin_action(admin_id, "bulk_ban", f"{len(ids)} users")
        await update.message.reply_text(f"✅ {len(ids)} users banned.")

    elif step == "u_shadow":
        if text.strip().isdigit():
            c.execute("UPDATE users SET is_shadow_banned = 1 WHERE user_id = ?", (int(text.strip()),))
            conn.commit()
            await update.message.reply_text(f"👻 User {text.strip()} shadow-banned.")

    elif step == "u_unshadow":
        if text.strip().isdigit():
            c.execute("UPDATE users SET is_shadow_banned = 0 WHERE user_id = ?", (int(text.strip()),))
            conn.commit()
            await update.message.reply_text(f"👻 User {text.strip()} un-shadow-banned.")

    elif step == "s_setlimit":
        if text.isdigit():
            update_setting("max_limit", text)
            await update.message.reply_text(f"✅ Max limit set to {text}.")

    elif step == "s_setcooldown":
        if text.isdigit():
            update_setting("cooldown_seconds", text)
            await update.message.reply_text(f"✅ Cooldown set to {text}s.")

    elif step == "s_welcome":
        update_setting("welcome_text", text)
        await update.message.reply_text("✅ Welcome message updated.")

    elif step == "s_forcejoin":
        update_setting("force_join_channel", "" if text.strip().lower() == "off" else text.strip())
        await update.message.reply_text("✅ Force-join setting updated.")

    elif step == "s_addcmd":
        if "|" in text:
            cmd, resp = text.split("|", 1)
            c.execute("INSERT OR REPLACE INTO custom_commands (command, response) VALUES (?, ?)", (cmd.strip().lstrip("/"), resp.strip()))
            conn.commit()
            await update.message.reply_text(f"✅ /{cmd.strip()} added.")
        else:
            await update.message.reply_text("❌ Format: commandname | response text")

    elif step == "s_delcmd":
        c.execute("DELETE FROM custom_commands WHERE command = ?", (text.strip().lstrip("/"),))
        conn.commit()
        await update.message.reply_text("✅ Removed (if it existed).")

    elif step == "sec_addadmin":
        if text.strip().isdigit():
            c.execute("INSERT OR REPLACE INTO admins (user_id, level, added_by, added_on) VALUES (?, 'admin', ?, ?)",
                       (int(text.strip()), admin_id, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            log_admin_action(admin_id, "add_admin", text.strip())
            await update.message.reply_text(f"✅ {text.strip()} ab admin hai.")

    elif step == "sec_removeadmin":
        if text.strip().isdigit() and int(text.strip()) != OWNER_ID:
            c.execute("DELETE FROM admins WHERE user_id = ?", (int(text.strip()),))
            conn.commit()
            log_admin_action(admin_id, "remove_admin", text.strip())
            await update.message.reply_text(f"✅ {text.strip()} admin se hata diya.")
        else:
            await update.message.reply_text("❌ Owner ko remove nahi kar sakte.")

    elif step == "b_await_content":
        if update.message.photo:
            content = {"type": "photo", "file_id": update.message.photo[-1].file_id, "text": update.message.caption or ""}
        elif update.message.video:
            content = {"type": "video", "file_id": update.message.video.file_id, "text": update.message.caption or ""}
        elif update.message.document:
            content = {"type": "document", "file_id": update.message.document.file_id, "text": update.message.caption or ""}
        else:
            content = {"type": "text", "text": update.message.text or ""}
        context.user_data["bcast_content"] = content
        context.user_data.pop("admin_step", None)
        await admin_broadcast_target_menu(update, context, is_message=True)
        return

    context.user_data.pop("admin_step", None)


# ================= SCHEDULED JOBS =================
async def job_daily_summary(context: ContextTypes.DEFAULT_TYPE):
    c.execute("SELECT COUNT(*) FROM users")
    total = c.fetchone()[0]
    today = datetime.utcnow().strftime("%Y-%m-%d")
    c.execute("SELECT COUNT(*) FROM users WHERE joined LIKE ?", (today + "%",))
    new_today = c.fetchone()[0]
    text = f"📅 <b>Daily Summary</b>\n\n👥 Total users: {total}\n🆕 New today: {new_today}\n🔁 Total generations: {get_setting('total_generates')}"
    for admin_id in _all_admin_ids():
        try:
            await context.bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            pass


async def job_autobackup(context: ContextTypes.DEFAULT_TYPE):
    if get_setting("autobackup") != "1":
        return
    conn.commit()
    for admin_id in _all_admin_ids():
        try:
            await context.bot.send_document(admin_id, open("bot_data.db", "rb"), caption="🔁 Auto daily backup")
        except Exception:
            pass


async def job_check_tempbans(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    c.execute("DELETE FROM banned_users WHERE until IS NOT NULL AND until <= ?", (now,))
    conn.commit()


# ================= ERROR HANDLER =================
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception while handling an update:", exc_info=context.error)
    for admin_id in _all_admin_ids():
        try:
            await context.bot.send_message(admin_id, f"⚠️ <b>Bot Error</b>\n<code>{html.escape(str(context.error))[:500]}</code>", parse_mode="HTML")
        except Exception:
            pass
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("⚠️ Something went wrong. Please /start again.")
    except Exception:
        pass


# ================= DOCUMENT ROUTER (restore .db handling) =================
async def document_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id) and update.message.document and update.message.document.file_name.endswith(".db"):
        await restore_db_file(update, context)
        return
    if "admin_step" in context.user_data and is_admin(update.effective_user.id):
        await admin_text_handler(update, context)


# ================= MAIN =================
def main():
    keep_alive()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("admin", admin_panel))

    app.add_handler(CallbackQueryHandler(check_join_callback, pattern=r"^check_join$"))
    app.add_handler(CallbackQueryHandler(handle_mode, pattern=r"^mode_"))
    app.add_handler(CallbackQueryHandler(handle_font_choice, pattern=r"^f_"))
    app.add_handler(CallbackQueryHandler(handle_emoji_choice, pattern=r"^style_"))
    app.add_handler(CallbackQueryHandler(handle_ending_choice, pattern=r"^end_"))
    app.add_handler(CallbackQueryHandler(handle_format_choice, pattern=r"^fmt_"))
    app.add_handler(CallbackQueryHandler(preview_fonts, pattern=r"^preview_fonts$"))
    app.add_handler(CallbackQueryHandler(back_to_main, pattern=r"^back_main$"))
    app.add_handler(CallbackQueryHandler(my_stats_btn, pattern=r"^my_stats$"))
    app.add_handler(CallbackQueryHandler(help_btn, pattern=r"^help_btn$"))

    app.add_handler(CallbackQueryHandler(adm_back, pattern=r"^adm_back$"))
    app.add_handler(CallbackQueryHandler(adm_dashboard, pattern=r"^adm_dashboard$"))
    app.add_handler(CallbackQueryHandler(adm_users, pattern=r"^adm_users$"))
    app.add_handler(CallbackQueryHandler(adm_bcast, pattern=r"^adm_bcast$"))
    app.add_handler(CallbackQueryHandler(adm_analytics, pattern=r"^adm_analytics$"))
    app.add_handler(CallbackQueryHandler(adm_settings, pattern=r"^adm_settings$"))
    app.add_handler(CallbackQueryHandler(adm_security, pattern=r"^adm_security$"))
    app.add_handler(CallbackQueryHandler(adm_data, pattern=r"^adm_data$"))
    app.add_handler(CallbackQueryHandler(adm_control, pattern=r"^adm_control$"))

    app.add_handler(CallbackQueryHandler(u_list, pattern=r"^u_list$"))
    app.add_handler(CallbackQueryHandler(u_leaderboard, pattern=r"^u_leaderboard$"))
    app.add_handler(CallbackQueryHandler(u_active, pattern=r"^u_active$"))
    app.add_handler(CallbackQueryHandler(u_prompt, pattern=r"^(u_search|u_ban|u_unban|u_bulkban|u_shadow|u_unshadow)$"))

    app.add_handler(CallbackQueryHandler(b_new, pattern=r"^b_new$"))
    app.add_handler(CallbackQueryHandler(bt_set_target, pattern=r"^(bt_all|bt_active|bt_new|bt_pin_toggle)$"))
    app.add_handler(CallbackQueryHandler(bt_confirm, pattern=r"^bt_confirm$"))
    app.add_handler(CallbackQueryHandler(bt_send_final, pattern=r"^bt_send_final$"))

    app.add_handler(CallbackQueryHandler(s_toggle_maint, pattern=r"^s_toggle_maint$"))
    app.add_handler(CallbackQueryHandler(s_prompt, pattern=r"^(s_setlimit|s_setcooldown|s_welcome|s_forcejoin|s_addcmd|s_delcmd)$"))
    app.add_handler(CallbackQueryHandler(s_listcmd, pattern=r"^s_listcmd$"))

    app.add_handler(CallbackQueryHandler(sec_logs, pattern=r"^sec_logs$"))
    app.add_handler(CallbackQueryHandler(sec_listadmins, pattern=r"^sec_listadmins$"))
    app.add_handler(CallbackQueryHandler(sec_prompt, pattern=r"^(sec_addadmin|sec_removeadmin)$"))

    app.add_handler(CallbackQueryHandler(d_backup, pattern=r"^d_backup$"))
    app.add_handler(CallbackQueryHandler(d_toggleauto, pattern=r"^d_toggleauto$"))
    app.add_handler(CallbackQueryHandler(d_resetstats_confirm, pattern=r"^d_resetstats$"))
    app.add_handler(CallbackQueryHandler(d_resetstats_go, pattern=r"^d_resetstats_go$"))
    app.add_handler(CallbackQueryHandler(d_restore_go, pattern=r"^d_restore_go$"))

    app.add_handler(CallbackQueryHandler(ctl_info, pattern=r"^ctl_info$"))
    app.add_handler(CallbackQueryHandler(ctl_logs, pattern=r"^ctl_logs$"))
    app.add_handler(CallbackQueryHandler(ctl_features, pattern=r"^ctl_features$"))
    app.add_handler(CallbackQueryHandler(toggle_feature, pattern=r"^tf_"))
    app.add_handler(CallbackQueryHandler(ctl_kill_confirm, pattern=r"^ctl_kill$"))
    app.add_handler(CallbackQueryHandler(ctl_kill_go, pattern=r"^ctl_kill_go$"))
    app.add_handler(CallbackQueryHandler(ctl_restart_confirm, pattern=r"^ctl_restart$"))
    app.add_handler(CallbackQueryHandler(ctl_restart_go, pattern=r"^ctl_restart_go$"))

    app.add_handler(MessageHandler(filters.Document.ALL, document_router))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO | filters.VIDEO) & ~filters.COMMAND, text_router))

    app.add_error_handler(error_handler)

    jq = app.job_queue
    jq.run_daily(job_daily_summary, time=datetime.strptime("00:00", "%H:%M").time())
    jq.run_daily(job_autobackup, time=datetime.strptime("00:30", "%H:%M").time())
    jq.run_repeating(job_check_tempbans, interval=600, first=60)

    print("🚀 Bot running — full admin panel + keep-alive server active!")
    app.run_polling()


if __name__ == "__main__":
    main()
