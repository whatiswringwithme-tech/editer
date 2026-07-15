import asyncio
import io
import logging
import re
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import llm_handler as llm
import youtube_handler as yth
from config import MAX_PLAYLIST_VIDEOS, MAX_TELEGRAM_MESSAGE

logger = logging.getLogger(__name__)

# حافظه‌ی موقت جلسات: session_id -> {"title": str, "text": str}
# چون بات شخصیه و حجم کاربر محدوده، نگه‌داری در RAM کافیه.
SESSIONS: dict[str, dict] = {}
_MAX_SESSIONS = 200  # سقف ساده برای جلوگیری از رشد بی‌حد حافظه

YOUTUBE_RE = re.compile(r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/\S+", re.IGNORECASE)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "سلام! 👋\n\n"
        "لینک ویدیو یا پلی‌لیست یوتیوب رو برام بفرست تا زیرنویسش رو برات بگیرم.\n"
        "بعد از دریافت زیرنویس، سه گزینه بهت نشون می‌دم:\n"
        "📄 متن خام زیرنویس\n"
        "🧠 خلاصه‌ی هوشمند (Gemini)\n"
        "✨ متن مرتب و ویرایش‌شده (Gemini)"
    )


def _safe_filename(name: str) -> str:
    name = re.sub(r"[^\w\-آ-ی ]+", "_", name or "output").strip()
    return name[:50] or "output"


def _store_session(title: str, text: str) -> str:
    if len(SESSIONS) >= _MAX_SESSIONS:
        # قدیمی‌ترین جلسه رو حذف کن (ساده‌ترین راه برای جلوگیری از رشد بی‌نهایت حافظه)
        oldest_key = next(iter(SESSIONS))
        SESSIONS.pop(oldest_key, None)
    session_id = uuid.uuid4().hex[:12]
    SESSIONS[session_id] = {"title": title, "text": text}
    return session_id


async def send_long_text(message, text: str, filename: str = "output.txt"):
    """اگه متن کوتاه باشه به صورت پیام، در غیر این صورت به صورت فایل txt ارسال می‌شه."""
    if len(text) <= MAX_TELEGRAM_MESSAGE:
        await message.reply_text(text)
        return
    bio = io.BytesIO(text.encode("utf-8"))
    bio.name = filename
    await message.reply_document(
        document=bio,
        filename=filename,
        caption="📎 متن به دلیل طولانی بودن به‌صورت فایل ارسال شد.",
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()

    if not YOUTUBE_RE.search(text):
        await update.message.reply_text(
            "یک لینک معتبر یوتیوب (ویدیو یا پلی‌لیست) بفرست تا شروع کنم."
        )
        return

    url = text
    status_msg = await update.message.reply_text("⏳ در حال بررسی لینک...")

    try:
        videos = []
        if yth.is_playlist(url):
            await status_msg.edit_text("📃 در حال بررسی پلی‌لیست...")
            videos = await yth.get_video_list(url)
            if len(videos) > 1:
                if len(videos) > MAX_PLAYLIST_VIDEOS:
                    await status_msg.edit_text(
                        f"⚠️ این پلی‌لیست {len(videos)} ویدیو داره. برای جلوگیری از تایم‌اوت "
                        f"فقط {MAX_PLAYLIST_VIDEOS} ویدیوی اول پردازش می‌شه."
                    )
                    videos = videos[:MAX_PLAYLIST_VIDEOS]
                    await asyncio.sleep(1.5)
            # اگه get_video_list فقط یک آیتم برگردونده باشه یعنی در واقع تک‌ویدیو بوده
        else:
            videos = [{"url": url, "title": None}]

        combined_parts = []
        failed = []
        total = len(videos)

        for i, v in enumerate(videos, start=1):
            try:
                await status_msg.edit_text(f"🎬 در حال دریافت زیرنویس ویدیو {i} از {total}...")
            except Exception:
                pass  # اگه ادیت پیام fail بشه (مثلاً rate limit)، مهم نیست، ادامه بده

            result = await yth.fetch_subtitles_for_video(v["url"])
            if result["ok"]:
                vid_title = result["title"] or v.get("title") or f"ویدیو {i}"
                header = f"### {vid_title}" if total > 1 else ""
                combined_parts.append(f"{header}\n{result['text']}".strip())
            else:
                vid_title = v.get("title") or v["url"]
                failed.append((vid_title, result["error"]))

        if not combined_parts:
            error_note = ""
            if any(err == "bot_check" for _, err in failed):
                error_note = (
                    "\n\n⚠️ یوتیوب درخواست سرور رو به‌عنوان بات تشخیص داده "
                    "(مشکل شناخته‌شده‌ی سرورهای ابری مثل Render). چند دقیقه دیگه دوباره امتحان کن، "
                    "یا اگه مکرر تکرار شد، از فایل کوکی (COOKIES_FILE در config.py) استفاده کن."
                )
            elif any(err == "no_subtitles" for _, err in failed):
                error_note = "\n\nℹ️ این ویدیو(ها) اصلاً زیرنویس (نه دستی، نه خودکار) نداشتن."
            await status_msg.edit_text("❌ نتونستم زیرنویسی برای این لینک پیدا کنم." + error_note)
            return

        full_text = "\n\n".join(combined_parts)
        first_title = videos[0].get("title") or "زیرنویس یوتیوب"
        session_id = _store_session(first_title, full_text)

        note = ""
        if failed:
            note = f"\n\n⚠️ زیرنویس {len(failed)} مورد از {total} ویدیو قابل دریافت نبود."

        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📄 متن خام", callback_data=f"raw:{session_id}")],
                [InlineKeyboardButton("🧠 خلاصه (AI)", callback_data=f"summary:{session_id}")],
                [InlineKeyboardButton("✨ متن مرتب‌شده (AI)", callback_data=f"clean:{session_id}")],
            ]
        )
        await status_msg.edit_text(
            f"✅ زیرنویس {len(combined_parts)} ویدیو دریافت شد.{note}\n\n"
            "حالا انتخاب کن چه خروجی‌ای می‌خوای:",
            reply_markup=keyboard,
        )

    except Exception as e:
        logger.exception("خطا در پردازش لینک یوتیوب")
        try:
            await status_msg.edit_text(f"❌ خطایی پیش اومد: {e}")
        except Exception:
            await update.message.reply_text(f"❌ خطایی پیش اومد: {e}")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        mode, session_id = query.data.split(":", 1)
    except ValueError:
        return

    session = SESSIONS.get(session_id)
    if not session:
        await query.message.reply_text("⌛ این جلسه منقضی شده. لطفاً دوباره لینک رو بفرست.")
        return

    text = session["text"]
    title = session["title"]
    fname_base = _safe_filename(title)

    if mode == "raw":
        await send_long_text(query.message, text, filename=f"{fname_base}_raw.txt")
        return

    if mode not in ("summary", "clean"):
        return

    processing_msg = await query.message.reply_text("🤖 در حال پردازش با هوش مصنوعی...")
    try:
        if mode == "summary":
            result = await llm.summarize_text(text)
            fname = f"{fname_base}_summary.txt"
        else:
            result = await llm.clean_text(text)
            fname = f"{fname_base}_clean.txt"

        try:
            await processing_msg.delete()
        except Exception:
            pass

        await send_long_text(query.message, result, filename=fname)

    except Exception as e:
        logger.exception("خطا در پردازش هوش مصنوعی")
        try:
            await processing_msg.edit_text(f"❌ خطا در پردازش هوش مصنوعی: {e}")
        except Exception:
            await query.message.reply_text(f"❌ خطا در پردازش هوش مصنوعی: {e}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("خطای مدیریت‌نشده در پردازش آپدیت:", exc_info=context.error)
