"""
/song <naam ya YouTube link>

1) Video ki details (title, duration, channel, views) thumbnail ke saath card mein dikhata hai.
2) Card ke neeche 2 button: ᴍᴘ3 / ᴍᴘ4.
   - ᴍᴘ3 dabane par song chat mein audio file ki tarah (music player wali) bhejta hai.
   - ᴍᴘ4 dabane par video file bhejta hai.
Download wahi riteshyt API se hota hai jo /play aur /vplay use karte hain
(youtube.get_stream_url -> mp3, youtube.get_video_path -> mp4).
"""
import asyncio
import os
import re

import aiohttp
from pyrogram import filters
from pyrogram.types import Message, CallbackQuery, InlineKeyboardMarkup
from youtube_search import YoutubeSearch

import config
from clients import bot, LOGGER
from helpers import smallcaps_title, esc, duration_to_seconds
from play import _btn
from youtube import extract_video_id, track_from_id, get_stream_url, get_video_path, DOWNLOAD_DIR

_cache: dict = {}      # video_id -> details dict (button dabne par dobara search na karna pade)
_busy: set = set()     # (chat_id, message_id) jisme abhi download/upload chal raha hai


def _mention(u) -> str:
    return f'<a href="tg://user?id={u.id}">{esc(u.first_name or "user")}</a>'


async def _details(query: str):
    """Naam ya link se video details. Nahi mila to None."""
    loop = asyncio.get_event_loop()
    vid = extract_video_id(query)

    def _search():
        if vid:
            for r in YoutubeSearch(vid, max_results=5).to_dict() or []:
                if r.get("id") == vid:
                    return r
            return None
        res = YoutubeSearch(query, max_results=1).to_dict()
        return res[0] if res else None

    try:
        r = await loop.run_in_executor(None, _search)
    except Exception as e:
        LOGGER.warning(f"/song search fail: {e!r}")
        r = None

    if r and r.get("id"):
        return {
            "id": r["id"],
            "title": r.get("title") or "Unknown",
            "duration": r.get("duration") or "",
            "channel": r.get("channel") or "",
            "views": r.get("views") or "",
            "published": r.get("publish_time") or "",
        }
    if vid:  # search se nahi mila — yt-dlp / oEmbed fallback
        t = await track_from_id(vid)
        if t:
            return {"id": vid, "title": t["title"], "duration": t.get("duration") or "",
                    "channel": "", "views": "", "published": ""}
    return None


def _thumb_url(vid: str) -> str:
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


def _card_text(d: dict, user) -> str:
    lines = [f"<b>🎧 {smallcaps_title('song details')} :</b>\n", f"🎵 <b>{esc(d['title'])}</b>\n"]
    if d.get("duration"):
        lines.append(f"⏱ {smallcaps_title('duration')} : {esc(d['duration'])}")
    if d.get("channel"):
        lines.append(f"📺 {smallcaps_title('channel')} : {esc(d['channel'])}")
    if d.get("views"):
        lines.append(f"👁 {smallcaps_title('views')} : {esc(d['views'])}")
    if d.get("published"):
        lines.append(f"📅 {smallcaps_title('published')} : {esc(d['published'])}")
    lines.append(f"🔗 <a href=\"https://www.youtube.com/watch?v={d['id']}\">{smallcaps_title('youtube link')}</a>")
    lines.append(f"👤 {smallcaps_title('requested by')} : {_mention(user)}")
    lines.append(f"\n👇 {smallcaps_title('choose a format below')}")
    return "\n".join(lines)


def _card_keyboard(vid: str, uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        _btn("🎵 ᴍᴘ3", callback_data=f"sg|a|{vid}|{uid}", style="success"),
        _btn("🎬 ᴍᴘ4", callback_data=f"sg|v|{vid}|{uid}", style="primary"),
    ]])


@bot.on_message(filters.command("song"))
async def song_command(client, message: Message):
    query = message.text.split(None, 1)[1].strip() if len(message.command) > 1 else ""
    if not query and message.reply_to_message:
        query = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
    if not query:
        return await message.reply_text(
            f"❌ {smallcaps_title('give me a song name or youtube link too')}!\n"
            f"{smallcaps_title('example')} : `/song Kesariya`\n"
            f"{smallcaps_title('example')} : `/song https://youtu.be/ebZj_nrmH-c`"
        )
    if not message.from_user:
        return

    status = await message.reply_text(f"🔎 {smallcaps_title('searching')}...")
    d = await _details(query)
    if not d:
        return await status.edit_text(f"❌ {smallcaps_title('song not found')}.")
    _cache[d["id"]] = d

    text = _card_text(d, message.from_user)
    kb = _card_keyboard(d["id"], message.from_user.id)
    try:
        await message.reply_photo(_thumb_url(d["id"]), caption=text, reply_markup=kb)
    except Exception as e:
        LOGGER.warning(f"/song photo send fail, text fallback: {e!r}")
        await message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)
    try:
        await status.delete()
    except Exception:
        pass


async def _download_thumb(vid: str):
    """Audio/video ke liye thumbnail local file (fail ho to None)."""
    path = os.path.abspath(os.path.join(DOWNLOAD_DIR, f"{vid}_thumb.jpg"))
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(_thumb_url(vid), timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        with open(path, "wb") as f:
            f.write(data)
        return path
    except Exception as e:
        LOGGER.warning(f"thumb download fail: {e!r}")
        return None


def _safe_name(title: str) -> str:
    return re.sub(r"[\\/:*?\"<>|]+", " ", title).strip()[:80] or "song"


async def _set_caption(msg, text, kb=None):
    try:
        if msg.photo:
            await msg.edit_caption(text, reply_markup=kb)
        else:
            await msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            LOGGER.warning(f"/song card edit fail: {e!r}")


@bot.on_callback_query(filters.regex(r"^sg\|(a|v)\|([0-9A-Za-z_-]{11})\|(\d+)$"))
async def song_button(client, cq: CallbackQuery):
    _, kind, vid, uid = cq.data.split("|")
    if cq.from_user.id != int(uid):
        return await cq.answer("ᴛʜɪs ʀᴇǫᴜᴇsᴛ ɪs ɴᴏᴛ ʏᴏᴜʀs", show_alert=True)

    msg = cq.message
    key = (msg.chat.id, msg.id)
    if key in _busy:
        return await cq.answer("ᴘʟᴇᴀsᴇ ᴡᴀɪᴛ, ᴡᴏʀᴋɪɴɢ...", show_alert=False)
    _busy.add(key)
    await cq.answer("ᴘʀᴏᴄᴇssɪɴɢ...")

    d = _cache.get(vid) or await _details(f"https://www.youtube.com/watch?v={vid}") \
        or {"id": vid, "title": "Unknown", "duration": "", "channel": "", "views": "", "published": ""}
    _cache[vid] = d

    original_text = msg.caption.html if msg.photo and msg.caption else (msg.text.html if msg.text else "")
    original_kb = _card_keyboard(vid, int(uid))
    label = "ᴍᴘ3" if kind == "a" else "ᴍᴘ4"

    try:
        await _set_caption(msg, f"⏳ {smallcaps_title('downloading')} {label}...\n\n🎵 <b>{esc(d['title'])}</b>")
        path = await (get_stream_url(vid) if kind == "a" else get_video_path(vid))

        await _set_caption(msg, f"📤 {smallcaps_title('uploading')} {label}...\n\n🎵 <b>{esc(d['title'])}</b>")
        thumb = await _download_thumb(vid)
        secs = duration_to_seconds(d.get("duration"))
        cap = (
            f"🎵 <b>{esc(d['title'])}</b>\n"
            + (f"⏱ {smallcaps_title('duration')} : {esc(d['duration'])}\n" if d.get("duration") else "")
            + f"👤 {smallcaps_title('requested by')} : {_mention(cq.from_user)}"
        )
        fname = _safe_name(d["title"])

        async def _send(with_thumb: bool):
            kw = {"thumb": thumb} if (with_thumb and thumb) else {}
            if kind == "a":
                return await msg.reply_audio(
                    path, caption=cap, title=d["title"][:64], performer=(d.get("channel") or "YouTube")[:64],
                    duration=secs or 0, file_name=f"{fname}.mp3", **kw,
                )
            return await msg.reply_video(
                path, caption=cap, duration=secs or 0, supports_streaming=True,
                file_name=f"{fname}.mp4", **kw,
            )

        try:
            await _send(True)
        except Exception as e:
            LOGGER.warning(f"/song send with thumb fail, retry without: {e!r}")
            await _send(False)

        await _set_caption(msg, original_text, original_kb)   # card wapas buttons ke saath
    except Exception as e:
        LOGGER.warning(f"/song {kind} fail: {e!r}")
        await _set_caption(
            msg, f"❌ {smallcaps_title('could not download, try again later')}.\n\n{original_text}", original_kb
        )
    finally:
        _busy.discard(key)
