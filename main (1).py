import os
import re
import time
import json
import warnings
import textwrap
import html
import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes

import google.generativeai as genai
from google.generativeai.types import HarmCategory, HarmBlockThreshold

# ==========================================
# 🔴 تنظیمات حیاتی 🔴
# ==========================================
# ⚠️ توصیه امنیتی: این مقادیر رو با Environment Variables جایگزین کن
# چون توی این مکالمه افشا شدن، توکن/کلید رو حتماً rotate/revoke کن.
# ==========================================
# 🔴 تنظیمات حیاتی 🔴
# ==========================================
import os

GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "2052440844"))


if not TELEGRAM_BOT_TOKEN or not GOOGLE_API_KEY:
    raise ValueError("API Keys are missing! Please set them in Render Environment Variables.")
PROPERTIES_FILE = "properties_data.json"

# چند ثانیه صبر کنه بعد از آخرین فایل دریافتی، قبل از اینکه تصمیم بگیره
# این فایل‌ها تک فایل بودن یا یک دسته/پلی‌لیست هستن.
BATCH_DEBOUNCE_SECONDS = 3.0

warnings.filterwarnings("ignore")

try:
    genai.configure(api_key=GOOGLE_API_KEY)
    model = genai.GenerativeModel('gemini-2.5-flash')
except Exception as e:
    print(f"❌ خطا در تنظیم اولیه جمنای: {e}")

SAFETY_SETTINGS = {
    HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_NONE,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: HarmBlockThreshold.BLOCK_NONE,
}

# ==========================================
# مینی سرور برای زنده نگه‌داشتن ربات در Render
# ==========================================
_PING_COUNT = 0

def run_dummy_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            global _PING_COUNT
            _PING_COUNT += 1
            self.send_response(200)
            self.send_header('Content-type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(f"Bot is alive. pings={_PING_COUNT}".encode('utf-8'))

        def log_message(self, format, *args):
            # جلوگیری از شلوغ شدن لاگ‌های Render با هر پینگ
            return

    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), Handler)
    print(f"🌐 مینی‌سرور روی پورت {port} استارت خورد. (/ و /health هر دو 200 برمی‌گردونن)")
    server.serve_forever()

# ==========================================
# 🗂 مدیریت پراپرتی‌های Obsidian (ذخیره‌سازی دائمی روی دیسک)
# ==========================================
DEFAULT_PROPERTIES = {
    "order": ["up", "related", "tags"],
    "defs": {
        "up": {"type": "list", "values": []},
        "related": {"type": "list", "values": []},
        "tags": {"type": "tags", "values": []},
    }
}

TYPE_LABELS = {
    "list": "🔗 لیست لینک (مثل up / related)",
    "tags": "🏷 برچسب (تگ)",
    "text": "✏️ متن ساده تک‌مقداره",
}

def load_properties():
    if not os.path.exists(PROPERTIES_FILE):
        save_properties(DEFAULT_PROPERTIES)
    with open(PROPERTIES_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)

def save_properties(data):
    with open(PROPERTIES_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def build_frontmatter(selected):
    """selected: دیکشنری propname -> لیست مقادیر انتخاب‌شده برای این نوت خاص"""
    props = load_properties()
    lines = ["---"]
    for name in props['order']:
        vals = selected.get(name) or []
        if not vals:
            continue
        prop_type = props['defs'][name]['type']
        if prop_type == 'text':
            lines.append(f"{name}: {vals[0]}")
        elif prop_type == 'list':
            lines.append(f"{name}:")
            for v in vals:
                lines.append(f'  - "[[{v}]]"')
        else:  # tags
            lines.append(f"{name}:")
            for v in vals:
                lines.append(f"  - {v}")
    lines.append("---")
    return "\n".join(lines)

# ==========================================
# توابع پردازش متن با Gemini
# ==========================================
def clean_vtt_text(text):
    lines = text.split('\n')
    cleaned_lines = []
    seen_lines = set()
    for line in lines:
        if line.startswith(('WEBVTT', 'Kind:', 'Language:', 'Style:', '##')) or '-->' in line or line.startswith('<?xml'):
            continue
        clean_line = re.sub(r'<[^>]+>', ' ', line).strip()
        clean_line = html.unescape(clean_line)
        clean_line = re.sub(r'\s+', ' ', clean_line)
        if clean_line and clean_line not in seen_lines and not clean_line.isdigit():
            cleaned_lines.append(clean_line)
            seen_lines.add(clean_line)
            if len(seen_lines) > 5:
                seen_lines = set()
                seen_lines.add(clean_line)
    return " ".join(cleaned_lines)

def prepare_input_text(raw_text):
    """اگه فایل ورودی زیرنویس خام (vtt/srt) بود پاکسازی می‌کنه،
    وگرنه (متن ساده‌ی از قبل پاک‌شده) فقط نرمالایزش می‌کنه."""
    if 'WEBVTT' in raw_text[:200] or '-->' in raw_text[:2000]:
        return clean_vtt_text(raw_text)
    text = html.unescape(raw_text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return text

def get_summary(text, title):
    short_text = text[:8000]
    prompt = f"""
    Create a comprehensive Executive Summary (bullet points) for the video titled "{title}".
    Based on this text segment:
    {short_text}...
    """
    for attempt in range(3):
        try:
            response = model.generate_content(prompt, safety_settings=SAFETY_SETTINGS)
            return f"# Summary: {title}\n\n" + response.text
        except Exception as e:
            if "429" in str(e) or "Quota" in str(e):
                time.sleep(35)
            else:
                return f"❌ خطا در تولید خلاصه: {e}"
    return "Summary generation failed."

def process_chunk(chunk_text):
    prompt = f"""
    You are a professional editor.
    Task: Fix punctuation, grammar, and paragraphing for the following text.
    Rules:
    1. Do NOT summarize under any circumstances.
    2. Do NOT delete any information.
    3. Keep every single sentence exactly as it is in meaning, just format it correctly.
    4. Add a Heading (##) if the topic changes significantly.

    Text to fix:
    {chunk_text}
    """
    for attempt in range(3):
        try:
            response = model.generate_content(prompt, safety_settings=SAFETY_SETTINGS)
            return response.text
        except Exception as e:
            if "429" in str(e) or "Quota" in str(e):
                time.sleep(35)
            else:
                return chunk_text
    return chunk_text

def process_full_text_safe(text, title):
    chunks = textwrap.wrap(text, 5000, break_long_words=False, replace_whitespace=False)
    full_refined_text = f"# {title}\n\n## 📖 Full Transcript\n\n"
    for chunk in chunks:
        refined_chunk = process_chunk(chunk)
        full_refined_text += refined_chunk + "\n\n"
        time.sleep(8)
    return full_refined_text

# ==========================================
# ابزارهای کمکی برای ارسال به تلگرام
# ==========================================
def split_text_for_telegram(text, limit=4000):
    """متن رو طوری تکه‌تکه می‌کنه که هر تکه زیر محدودیت پیام تلگرام باشه،
    ترجیحاً سر خط‌ها بشکنه تا خروجی تمیز بمونه."""
    if len(text) <= limit:
        return [text]
    lines = text.split("\n")
    chunks = []
    current = ""
    for line in lines:
        candidate = current + ("\n" if current else "") + line
        if len(candidate) > limit:
            if current:
                chunks.append(current)
                current = ""
            if len(line) > limit:
                for i in range(0, len(line), limit):
                    chunks.append(line[i:i + limit])
            else:
                current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks

async def send_summary_as_messages(context, chat_id, title, summary_text):
    """خلاصه رو به‌صورت پیام تمیز تلگرامی (بدون فایل) می‌فرسته."""
    body = re.sub(r'^#\s*Summary:.*\n+', '', summary_text, count=1).strip()
    separator = "─" * min(max(len(title) + 2, 10), 30)
    header = f"📌 {title}\n{separator}\n\n"
    full = header + body
    for chunk in split_text_for_telegram(full):
        await context.bot.send_message(chat_id=chat_id, text=chunk)

# ==========================================
# کیبوردهای کمکی
# ==========================================
def mode_keyboard(is_admin):
    kb = [
        [InlineKeyboardButton("📑 خلاصه", callback_data="mode:summary")],
        [InlineKeyboardButton("✨ پردازش متن", callback_data="mode:process")],
    ]
    return InlineKeyboardMarkup(kb)

def procmode_keyboard(is_admin):
    kb = [[InlineKeyboardButton("📝 بدون Obsidian", callback_data="procmode:plain")]]
    if is_admin:
        kb.append([InlineKeyboardButton("🗂 با Obsidian", callback_data="procmode:obsidian")])
    return InlineKeyboardMarkup(kb)

def batch_mode_keyboard(is_admin):
    kb = [
        [InlineKeyboardButton("📑 خلاصه همه (پیام جدا جدا)", callback_data="batchmode:summary")],
        [InlineKeyboardButton("✨ پردازش همه (فایل جدا جدا)", callback_data="batchmode:process")],
    ]
    return InlineKeyboardMarkup(kb)

def batch_procmode_keyboard(is_admin):
    kb = [[InlineKeyboardButton("📝 بدون Obsidian", callback_data="batchprocmode:plain")]]
    if is_admin:
        kb.append([InlineKeyboardButton("🗂 با Obsidian (پراپرتی مشترک)", callback_data="batchprocmode:obsidian")])
    return InlineKeyboardMarkup(kb)

def render_properties_menu():
    props = load_properties()
    text = "📋 مدیریت پراپرتی‌های Obsidian\n\nیکی رو برای مدیریت انتخاب کن یا یکی جدید بساز:"
    kb = []
    for idx, name in enumerate(props['order']):
        kb.append([InlineKeyboardButton(f"⚙️ {name}", callback_data=f"props:manage:{idx}")])
    kb.append([InlineKeyboardButton("➕ افزودن پراپرتی جدید", callback_data="props:addprop")])
    return text, InlineKeyboardMarkup(kb)

def render_manage_property(idx):
    props = load_properties()
    if idx >= len(props['order']):
        return render_properties_menu()
    name = props['order'][idx]
    d = props['defs'][name]
    text = f"⚙️ پراپرتی: {name}\nنوع: {TYPE_LABELS.get(d['type'], d['type'])}\n\nمقادیر ذخیره‌شده (برای حذف لمس کن):"
    kb = []
    for vidx, val in enumerate(d['values']):
        kb.append([InlineKeyboardButton(f"❌ {val}", callback_data=f"props:delval:{idx}:{vidx}")])
    kb.append([InlineKeyboardButton("➕ افزودن مقدار جدید", callback_data=f"props:addval:{idx}")])
    kb.append([InlineKeyboardButton("🗑 حذف کل این پراپرتی", callback_data=f"props:delprop_ask:{idx}")])
    kb.append([InlineKeyboardButton("⬅️ بازگشت", callback_data="props:menu")])
    return text, InlineKeyboardMarkup(kb)

def render_property_picker(propidx, selected_for_this_prop):
    props = load_properties()
    if propidx >= len(props['order']):
        return None, None
    name = props['order'][propidx]
    d = props['defs'][name]
    total = len(props['order'])
    text = f"📌 پراپرتی: {name}  ({propidx + 1}/{total})\nمقادیر مورد نظر رو انتخاب کن (چندتایی مجازه):"
    kb = []
    for vidx, val in enumerate(d['values']):
        mark = "✅ " if val in selected_for_this_prop else "▫️ "
        kb.append([InlineKeyboardButton(f"{mark}{val}", callback_data=f"obs:toggle:{propidx}:{vidx}")])
    kb.append([InlineKeyboardButton("➕ مقدار جدید", callback_data=f"obs:addnew:{propidx}")])
    nav_label = "بعدی ➡️" if propidx < total - 1 else "✅ پایان و ساخت نوت"
    kb.append([InlineKeyboardButton(nav_label, callback_data=f"obs:goto:{propidx + 1}")])
    return text, InlineKeyboardMarkup(kb)

def safe_filename(name):
    return "".join(x for x in name if x.isalnum() or x in "._- ") or "output"

async def send_text_as_file(update_or_query, context, content, filename, chat_id):
    path = safe_filename(filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    await context.bot.send_document(chat_id=chat_id, document=open(path, 'rb'))
    os.remove(path)

# ==========================================
# صف‌بندی فایل‌های ارسالی پشت‌سرهم (تشخیص پلی‌لیست/دسته)
# ==========================================
# chat_id -> {"files": [{"filename","title","text"}...], "user_id": int, "task": asyncio.Task}
PENDING_BATCHES = {}

async def _finalize_batch_after_delay(chat_id, context):
    try:
        await asyncio.sleep(BATCH_DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return
    entry = PENDING_BATCHES.pop(chat_id, None)
    if not entry:
        return
    await _process_incoming_batch(chat_id, entry, context)

async def _process_incoming_batch(chat_id, entry, context):
    files = entry["files"]
    user_id = entry["user_id"]
    is_admin = user_id == ADMIN_CHAT_ID

    # حذف فایل‌های هم‌نام تکراری (مثلاً وقتی یک فایل دوبار فرستاده شده)
    seen_names = set()
    unique_files = []
    dup_count = 0
    for f in files:
        if f["filename"] in seen_names:
            dup_count += 1
            continue
        seen_names.add(f["filename"])
        unique_files.append(f)

    if len(unique_files) == 1:
        # فقط یک فایل واقعی بوده -> جریان تک‌فایل معمولی
        f = unique_files[0]
        context.user_data['transcript_text'] = f['text']
        context.user_data['transcript_title'] = f['title']
        context.user_data.pop('batch_files', None)
        await context.bot.send_message(chat_id, "✅ فایل دریافت شد. چیکار کنم؟", reply_markup=mode_keyboard(is_admin))
        return

    context.user_data['batch_files'] = unique_files
    context.user_data.pop('transcript_text', None)
    context.user_data.pop('transcript_title', None)

    dup_note = f"\n⚠️ {dup_count} فایل تکراری (هم‌نام) نادیده گرفته شد." if dup_count else ""
    names_preview = "\n".join(f"• {f['title']}" for f in unique_files[:10])
    more_note = f"\n… و {len(unique_files) - 10} فایل دیگه" if len(unique_files) > 10 else ""
    text = (
        f"✅ {len(unique_files)} فایل دریافت شد (به نظر یک دسته/پلی‌لیست میاد، چون اسم‌ها شبیه هم نیستن).{dup_note}\n\n"
        f"{names_preview}{more_note}\n\n"
        f"چیکار کنم؟"
    )
    await context.bot.send_message(chat_id, text, reply_markup=batch_mode_keyboard(is_admin))

# ==========================================
# هندلرهای ربات تلگرام
# ==========================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "سلام! فایل متنی زیرنویس (txt/md/srt/vtt) رو برام بفرست تا پردازشش کنم.\n\n"
        "می‌تونی یک فایل بفرستی، یا چند فایل پشت‌سرهم (مثل یک پلی‌لیست)، یا خودِ متن رو مستقیم پیست کنی.\n\n"
        "اگه چند فایل با اسم‌های متفاوت بفرستی، بات خودش تشخیص می‌ده که دسته‌ای هستن و برای همه‌شون یکجا ازت می‌پرسه چیکار کنه."
    )
    await update.message.reply_text(welcome_text)

async def properties_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔️ این قابلیت فقط برای مدیر بات فعاله.")
        return
    text, kb = render_properties_menu()
    await update.message.reply_text(text, reply_markup=kb)

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    document = update.message.document
    if not document.file_name.lower().endswith(('.txt', '.md', '.srt', '.vtt')):
        await update.message.reply_text("⚠️ لطفاً فقط فایل متنی (txt/md/srt/vtt) ارسال کن.")
        return

    file = await context.bot.get_file(document.file_id)
    file_bytes = await file.download_as_bytearray()
    raw_text = bytes(file_bytes).decode('utf-8', errors='ignore')
    clean_text = prepare_input_text(raw_text)

    if len(clean_text) < 20:
        await update.message.reply_text(f"⚠️ متن استخراج‌شده از «{document.file_name}» خیلی کوتاهه، نادیده گرفته شد.")
        return

    title = os.path.splitext(document.file_name)[0]
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    entry = PENDING_BATCHES.get(chat_id)
    if entry is None:
        entry = {"files": [], "user_id": user_id, "task": None}
        PENDING_BATCHES[chat_id] = entry

    entry["files"].append({"filename": document.file_name, "title": title, "text": clean_text})

    if entry.get("task"):
        entry["task"].cancel()
    entry["task"] = asyncio.create_task(_finalize_batch_after_delay(chat_id, context))

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    awaiting = context.user_data.get('awaiting')

    # ---------- حالت‌های در انتظار ورودی متنی ----------
    if awaiting == 'new_property_name':
        context.user_data['temp_new_prop_name'] = text.strip()
        context.user_data.pop('awaiting', None)
        kb = [
            [InlineKeyboardButton(TYPE_LABELS['list'], callback_data="props:type:list")],
            [InlineKeyboardButton(TYPE_LABELS['tags'], callback_data="props:type:tags")],
            [InlineKeyboardButton(TYPE_LABELS['text'], callback_data="props:type:text")],
        ]
        await update.message.reply_text("نوع این پراپرتی چیه؟", reply_markup=InlineKeyboardMarkup(kb))
        return

    if isinstance(awaiting, dict) and awaiting.get('type') == 'new_value':
        idx = awaiting['propidx']
        props = load_properties()
        if idx >= len(props['order']):
            context.user_data.pop('awaiting', None)
            await update.message.reply_text("⚠️ این پراپرتی دیگه وجود نداره.")
            return
        name = props['order'][idx]
        val = text.strip()
        if val and val not in props['defs'][name]['values']:
            props['defs'][name]['values'].append(val)
            save_properties(props)

        if awaiting.get('context') == 'notewiz':
            sel = context.user_data.setdefault('obs_selected', {}).setdefault(name, [])
            if val not in sel:
                sel.append(val)
            context.user_data.pop('awaiting', None)
            ptext, kb = render_property_picker(idx, sel)
            await update.message.reply_text(ptext, reply_markup=kb)
        else:
            context.user_data.pop('awaiting', None)
            ptext, kb = render_manage_property(idx)
            await update.message.reply_text(ptext, reply_markup=kb)
        return

    # ---------- در غیر این صورت: خود پیام رو متن زیرنویس در نظر بگیر ----------
    clean_text = prepare_input_text(text)
    if len(clean_text) < 20:
        await update.message.reply_text("متن خیلی کوتاهه. فایل زیرنویس رو بفرست یا متن کامل رو پیست کن.")
        return

    context.user_data['transcript_text'] = clean_text
    context.user_data['transcript_title'] = clean_text[:40].strip() or "Untitled"
    context.user_data.pop('batch_files', None)
    is_admin = update.effective_user.id == ADMIN_CHAT_ID
    await update.message.reply_text("✅ متن دریافت شد. چیکار کنم؟", reply_markup=mode_keyboard(is_admin))

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = update.effective_user.id
    is_admin = user_id == ADMIN_CHAT_ID
    chat_id = update.effective_chat.id

    # ---------- انتخاب حالت اصلی (تک فایل) ----------
    if data == "mode:summary":
        transcript = context.user_data.get('transcript_text')
        title = context.user_data.get('transcript_title', 'Untitled')
        if not transcript:
            await query.edit_message_text("⚠️ اول فایل زیرنویس یا متن رو بفرست.")
            return
        await query.edit_message_text("🧠 در حال تولید خلاصه...")
        summary = await asyncio.to_thread(get_summary, transcript, title)
        await query.edit_message_text("✅ خلاصه آماده شد.")
        await send_summary_as_messages(context, chat_id, title, summary)
        return

    if data == "mode:process":
        await query.edit_message_text("چطور پردازش کنم؟", reply_markup=procmode_keyboard(is_admin))
        return

    if data == "procmode:plain":
        transcript = context.user_data.get('transcript_text')
        title = context.user_data.get('transcript_title', 'Untitled')
        if not transcript:
            await query.edit_message_text("⚠️ اول فایل زیرنویس یا متن رو بفرست.")
            return
        await query.edit_message_text("🧠 در حال پردازش متن (بدون حذف جمله‌ای)...")
        processed = await asyncio.to_thread(process_full_text_safe, transcript, title)
        await query.edit_message_text("✅ پردازش تمام شد. در حال ارسال...")
        await send_text_as_file(update, context, processed, f"{title}_Processed.txt", chat_id)
        return

    if data == "procmode:obsidian":
        if not is_admin:
            await query.edit_message_text("⛔️ این قابلیت فقط برای مدیر بات فعاله.")
            return
        transcript = context.user_data.get('transcript_text')
        title = context.user_data.get('transcript_title', 'Untitled')
        if not transcript:
            await query.edit_message_text("⚠️ اول فایل زیرنویس یا متن رو بفرست.")
            return
        await query.edit_message_text("🧠 در حال پردازش متن (بدون حذف جمله‌ای)...")
        processed = await asyncio.to_thread(process_full_text_safe, transcript, title)
        context.user_data['obs_processed_text'] = processed
        context.user_data['batch_pending_obsidian'] = False

        props = load_properties()
        context.user_data['obs_selected'] = {name: [] for name in props['order']}
        ptext, kb = render_property_picker(0, [])
        if ptext is None:
            await finalize_obsidian_note(query, context)
            return
        await query.edit_message_text(ptext, reply_markup=kb)
        return

    # ---------- انتخاب حالت اصلی (دسته/پلی‌لیست) ----------
    if data == "batchmode:summary":
        files = context.user_data.get('batch_files', [])
        if not files:
            await query.edit_message_text("⚠️ فایل‌ها یافت نشد، دوباره فایل‌ها رو بفرست.")
            return
        total = len(files)
        await query.edit_message_text(f"🧠 در حال تولید خلاصه برای {total} فایل، به ترتیب...")
        for i, f in enumerate(files, 1):
            summary = await asyncio.to_thread(get_summary, f['text'], f['title'])
            await send_summary_as_messages(context, chat_id, f['title'], summary)
            await asyncio.sleep(1)
        await context.bot.send_message(chat_id, f"✅ خلاصه هر {total} فایل ارسال شد.")
        context.user_data.pop('batch_files', None)
        return

    if data == "batchmode:process":
        files = context.user_data.get('batch_files', [])
        if not files:
            await query.edit_message_text("⚠️ فایل‌ها یافت نشد، دوباره فایل‌ها رو بفرست.")
            return
        await query.edit_message_text("چطور پردازش کنم؟", reply_markup=batch_procmode_keyboard(is_admin))
        return

    if data == "batchprocmode:plain":
        files = context.user_data.get('batch_files', [])
        if not files:
            await query.edit_message_text("⚠️ فایل‌ها یافت نشد، دوباره فایل‌ها رو بفرست.")
            return
        total = len(files)
        await query.edit_message_text(f"🧠 در حال پردازش {total} فایل، هر کدوم به محض تموم شدن جدا ارسال می‌شه...")
        for i, f in enumerate(files, 1):
            await context.bot.send_message(chat_id, f"⏳ فایل {i}/{total}: «{f['title']}» در حال پردازش...")
            processed = await asyncio.to_thread(process_full_text_safe, f['text'], f['title'])
            await send_text_as_file(None, context, processed, f"{f['title']}_Processed.txt", chat_id)
        await context.bot.send_message(chat_id, f"✅ همه {total} فایل پردازش و ارسال شدند.")
        context.user_data.pop('batch_files', None)
        return

    if data == "batchprocmode:obsidian":
        if not is_admin:
            await query.edit_message_text("⛔️ این قابلیت فقط برای مدیر بات فعاله.")
            return
        files = context.user_data.get('batch_files', [])
        if not files:
            await query.edit_message_text("⚠️ فایل‌ها یافت نشد، دوباره فایل‌ها رو بفرست.")
            return
        context.user_data['batch_pending_obsidian'] = True
        props = load_properties()
        context.user_data['obs_selected'] = {name: [] for name in props['order']}
        ptext, kb = render_property_picker(0, [])
        if ptext is None:
            await finalize_obsidian_batch(query, context, chat_id)
            return
        await query.edit_message_text(
            "این پراپرتی‌ها برای هر " + str(len(files)) + " فایل یکسان اعمال می‌شن:\n\n" + ptext,
            reply_markup=kb,
        )
        return

    # ---------- انتخاب مقادیر پراپرتی برای نوت جاری (تک یا دسته) ----------
    if data.startswith("obs:toggle:"):
        _, _, propidx, vidx = data.split(":")
        propidx, vidx = int(propidx), int(vidx)
        props = load_properties()
        name = props['order'][propidx]
        val = props['defs'][name]['values'][vidx]
        sel = context.user_data.setdefault('obs_selected', {}).setdefault(name, [])
        if val in sel:
            sel.remove(val)
        else:
            sel.append(val)
        ptext, kb = render_property_picker(propidx, sel)
        await query.edit_message_text(ptext, reply_markup=kb)
        return

    if data.startswith("obs:addnew:"):
        propidx = int(data.split(":")[2])
        context.user_data['awaiting'] = {'type': 'new_value', 'context': 'notewiz', 'propidx': propidx}
        await query.edit_message_text("مقدار جدید رو تایپ و بفرست (هم به حافظه اضافه می‌شه، هم به همین نوت):")
        return

    if data.startswith("obs:goto:"):
        newidx = int(data.split(":")[2])
        props = load_properties()
        if newidx >= len(props['order']):
            if context.user_data.get('batch_pending_obsidian'):
                await finalize_obsidian_batch(query, context, chat_id)
            else:
                await finalize_obsidian_note(query, context)
            return
        name = props['order'][newidx]
        sel = context.user_data.setdefault('obs_selected', {}).setdefault(name, [])
        ptext, kb = render_property_picker(newidx, sel)
        await query.edit_message_text(ptext, reply_markup=kb)
        return

    # ---------- مدیریت پراپرتی‌ها (/properties) ----------
    if not is_admin and data.startswith("props:"):
        await query.edit_message_text("⛔️ این قابلیت فقط برای مدیر بات فعاله.")
        return

    if data == "props:menu":
        text, kb = render_properties_menu()
        await query.edit_message_text(text, reply_markup=kb)
        return

    if data == "props:addprop":
        context.user_data['awaiting'] = 'new_property_name'
        await query.edit_message_text("اسم پراپرتی جدید رو بفرست:")
        return

    if data.startswith("props:type:"):
        ptype = data.split(":")[2]
        name = context.user_data.pop('temp_new_prop_name', None)
        if not name:
            await query.edit_message_text("⚠️ مشکلی پیش اومد، دوباره از /properties امتحان کن.")
            return
        props = load_properties()
        if name in props['defs']:
            await query.edit_message_text(f"⚠️ پراپرتی «{name}» از قبل وجود داره.")
            return
        props['order'].append(name)
        props['defs'][name] = {'type': ptype, 'values': []}
        save_properties(props)
        text, kb = render_properties_menu()
        await query.edit_message_text(f"✅ پراپرتی «{name}» اضافه شد.", reply_markup=kb)
        return

    if data.startswith("props:manage:"):
        idx = int(data.split(":")[2])
        text, kb = render_manage_property(idx)
        await query.edit_message_text(text, reply_markup=kb)
        return

    if data.startswith("props:addval:"):
        idx = int(data.split(":")[2])
        context.user_data['awaiting'] = {'type': 'new_value', 'context': 'manage', 'propidx': idx}
        await query.edit_message_text("مقدار جدید رو تایپ و بفرست:")
        return

    if data.startswith("props:delval:"):
        _, _, idx, vidx = data.split(":")
        idx, vidx = int(idx), int(vidx)
        props = load_properties()
        name = props['order'][idx]
        if 0 <= vidx < len(props['defs'][name]['values']):
            props['defs'][name]['values'].pop(vidx)
            save_properties(props)
        text, kb = render_manage_property(idx)
        await query.edit_message_text(text, reply_markup=kb)
        return

    if data.startswith("props:delprop_ask:"):
        idx = int(data.split(":")[2])
        props = load_properties()
        name = props['order'][idx]
        kb = [
            [InlineKeyboardButton("✅ بله، حذف کن", callback_data=f"props:delprop_yes:{idx}")],
            [InlineKeyboardButton("❌ انصراف", callback_data=f"props:manage:{idx}")],
        ]
        await query.edit_message_text(f"مطمئنی می‌خوای پراپرتی «{name}» و کل تاریخچه‌ش حذف بشه؟", reply_markup=InlineKeyboardMarkup(kb))
        return

    if data.startswith("props:delprop_yes:"):
        idx = int(data.split(":")[2])
        props = load_properties()
        name = props['order'].pop(idx)
        props['defs'].pop(name, None)
        save_properties(props)
        text, kb = render_properties_menu()
        await query.edit_message_text(f"🗑 پراپرتی «{name}» حذف شد.", reply_markup=kb)
        return

async def finalize_obsidian_note(query, context):
    processed = context.user_data.get('obs_processed_text', '')
    title = context.user_data.get('transcript_title', 'Untitled')
    selected = context.user_data.get('obs_selected', {})
    frontmatter = build_frontmatter(selected)
    final_content = frontmatter + "\n\n" + processed
    filename = f"{title}_Obsidian.md"

    chat_id = query.message.chat_id
    await query.edit_message_text("✅ نوت Obsidian آماده شد. در حال ارسال...")
    await send_text_as_file(None, context, final_content, filename, chat_id)

    for key in ('obs_processed_text', 'obs_selected', 'transcript_text', 'transcript_title'):
        context.user_data.pop(key, None)

async def finalize_obsidian_batch(query, context, chat_id):
    """پراپرتی‌های انتخاب‌شده رو یکبار می‌گیره و برای همه فایل‌های دسته یکسان اعمال می‌کنه،
    و هر فایل رو جدا جدا (بعد از پردازش) می‌فرسته."""
    files = context.user_data.get('batch_files', [])
    selected = context.user_data.get('obs_selected', {})
    frontmatter = build_frontmatter(selected)
    total = len(files)

    if query:
        await query.edit_message_text(f"🧠 در حال ساخت {total} نوت Obsidian با پراپرتی‌های مشترک، هر کدوم جدا جدا ارسال می‌شه...")

    for i, f in enumerate(files, 1):
        await context.bot.send_message(chat_id, f"⏳ فایل {i}/{total}: «{f['title']}» در حال پردازش...")
        processed = await asyncio.to_thread(process_full_text_safe, f['text'], f['title'])
        final_content = frontmatter + "\n\n" + processed
        filename = f"{f['title']}_Obsidian.md"
        await send_text_as_file(None, context, final_content, filename, chat_id)

    await context.bot.send_message(chat_id, f"✅ همه {total} نوت Obsidian ساخته و ارسال شدند.")
    for key in ('batch_files', 'obs_selected', 'batch_pending_obsidian'):
        context.user_data.pop(key, None)

def main():
    threading.Thread(target=run_dummy_server, daemon=True).start()

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("properties", properties_command))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_callback))

    print("🤖 ربات تلگرام در حال اجراست...")
    app.run_polling()

if __name__ == "__main__":
    main()
