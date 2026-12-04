import asyncio
import os
import random
import re
import time

from pyrogram import filters, StopPropagation
from pyrogram.enums import ChatMemberStatus, ButtonStyle, ParseMode
from pyrogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InputMediaPhoto,
)
from pytgcalls.types.input_stream import AudioPiped, AudioVideoPiped
try:
    from pytgcalls.types.input_stream.quality import (
        LowQualityVideo, MediumQualityVideo, HighQualityVideo,
    )
    _VIDEO_QUALITY = {
        "low": LowQualityVideo, "medium": MediumQualityVideo, "high": HighQualityVideo,
    }.get(str(config.VIDEO_QUALITY).lower(), LowQualityVideo)()
except Exception:  # purana/alag pytgcalls — default quality par chalega
    _VIDEO_QUALITY = None
from pytgcalls.exceptions import NoActiveGroupCall
from pyrogram.raw import functions as raw_functions

import config
import db
import music_queue as q
import progress
import botstate
import store
import assistants as pool
from clients import bot, LOGGER, START_TIME
from youtube import search_track, resolve_track, get_stream_url, get_video_path, search_related_track, fetch_clean_title
from helpers import (
    smallcaps,
    smallcaps_title,
    format_duration,
    fancy_italic,
    duration_to_seconds,
    format_uptime,
    blockquote,
    expandable_blockquote,
    esc,
    FOOTER_LINE,
)
from nowplaying import generate_now_playing_card
from assistant_join import ensure_assistant_in_chat


def _call(chat_id: int):
    """Is chat ke liye assigned assistant ka PyTgCalls."""
    return pool.get_call(chat_id)


def _cl(chat_id: int):
    """Is chat ke liye assigned assistant ka pyrogram Client."""
    return pool.get_client(chat_id)

async def _speed_file(path: str, speed: float) -> str:
    """ffmpeg se speed-adjusted copy banata hai (atempo 0.5–2.0)."""
    base, ext = os.path.splitext(path)
    out = f"{base}_x{speed}{ext or '.mp3'}"
    if os.path.isfile(out) and os.path.getsize(out) > 20_000:
        return out
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-i", path, "-vn", "-filter:a", f"atempo={speed}", out,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await asyncio.wait_for(proc.wait(), timeout=180)
    if proc.returncode != 0 or not os.path.isfile(out):
        raise RuntimeError("ffmpeg speed convert fail")
    return out


async def _piped(chat_id: int, track: dict, start=0):
    """Track ke liye AudioPiped banata hai — chat ki speed setting aur start offset ke saath."""
    path = track["stream_url"]

    # /vplay /cvplay — video track: assistant VC mein video (screen share) chalata hai.
    # (Speed change sirf audio tracks par lagta hai; video 1x par hi chalta hai.)
    if track.get("video"):
        kwargs = {"video_parameters": _VIDEO_QUALITY} if _VIDEO_QUALITY else {}
        if start and int(start) > 0:
            kwargs["additional_ffmpeg_parameters"] = f"-ss {int(start)}"
        return AudioVideoPiped(path, **kwargs)

    speed = q.get_speed(chat_id)
    if speed != 1.0:
        try:
            path = await _speed_file(path, speed)
        except Exception as e:
            LOGGER.warning(f"Speed file fail ({speed}x), normal speed par chala rahe hain: {e!r}")
            q.set_speed(chat_id, 1.0)
    if start and int(start) > 0:
        return AudioPiped(path, additional_ffmpeg_parameters=f"-ss {int(start)}")
    return AudioPiped(path)


OWNER_FILTER = filters.user(config.OWNER_ID) if config.OWNER_ID else filters.create(lambda _, __, ___: False)

ADMIN_STATUSES = (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)

# /addvd chalane ke baad owner ki agli image/video/gif ka wait karte hain (private start message)
_pending_addvd = set()

# /addvd2 chalane ke baad owner ki agli image/video/gif ka wait karte hain (GROUP start message)
_pending_addvd2 = set()

_SEND_MEDIA_MAP_NAME = {"photo": "send_photo", "video": "send_video", "animation": "send_animation"}


# ---------------------------------------------------------------------------
# Peer cache helper — "Peer id invalid" error se bachne ke liye.
# Assistant account jab kisi chat mein direct koi update receive nahi karta
# (sirf VC join karta hai), to pyrogram uska peer/access_hash cache nahi kar
# paata aur baad mein change_stream/leave_group_call fail ho jaata hai.
# Isliye error aane par ek baar dialogs refresh karke retry karte hain.
# ---------------------------------------------------------------------------
async def _refresh_assistant_peers(chat_id: int = None):
    try:
        client = _cl(chat_id) if chat_id is not None else pool.pool[0].client
        async for _ in client.get_dialogs():
            pass
    except Exception as e:
        LOGGER.warning(f"Peer refresh fail: {e}")


def _is_peer_error(e: Exception) -> bool:
    return isinstance(e, ValueError) and "Peer id invalid" in str(e)


# ---------------------------------------------------------------------------
# Koi manually voice chat start na kare to bhi /play kaam kare — assistant
# (userbot) khud group ka voice chat shuru kar deta hai, phir usi mein join
# ho jaata hai. NOTE: Yeh sirf tabhi kaam karega jab assistant account ke
# paas is group mein voice chat start karne ka right ho (group admin ho, ya
# group ki setting "all members can start voice chats" allow karti ho) —
# warna Telegram CHAT_ADMIN_REQUIRED jaisa error dega aur hum purane manual
# wale message par fallback kar jaayenge.
# ---------------------------------------------------------------------------
async def _auto_start_group_call(chat_id: int) -> bool:
    try:
        peer = await _cl(chat_id).resolve_peer(chat_id)
        await _cl(chat_id).invoke(
            raw_functions.phone.CreateGroupCall(
                peer=peer,
                random_id=random.randint(1, 2_147_483_647),
            )
        )
        return True
    except Exception as e:
        LOGGER.warning(f"Auto voice-chat start fail (chat {chat_id}): {e}")
        return False


# ---------------------------------------------------------------------------
# Admin / owner check — /skip /pause /resume /stop /reload sirf group admin
# ya bot OWNER_ID ke liye. Normal user sirf /play use kar sakta hai.
# ---------------------------------------------------------------------------
async def _is_group_admin(client, chat_id: int, user_id: int) -> bool:
    if config.OWNER_ID and user_id == config.OWNER_ID:
        return True
    if store.is_sudo(user_id) or store.is_auth(chat_id, user_id):
        return True
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in ADMIN_STATUSES
    except Exception:
        return False


ADMIN_ONLY_TEXT = f"❌ {smallcaps_title('only a group admin or the owner can use this command')}."

NOT_YOUR_REQUEST_TEXT = (
    f"❌ {smallcaps_title('this is not your request')}!\n"
    f"{smallcaps_title('only the person who requested this track, or a group admin/owner, can control it')}."
)


# ---------------------------------------------------------------------------
# Control-permission check — /skip /pause /resume /stop (aur inke inline
# buttons) sirf 3 log use kar sakte hain: jisne current track request kiya
# tha, group admin, ya bot owner. Baaki normal users ko NOT_YOUR_REQUEST_TEXT
# dikhaya jaata hai.
# ---------------------------------------------------------------------------
async def _can_control(client, chat_id: int, user_id: int) -> bool:
    if await _is_group_admin(client, chat_id, user_id):
        return True
    track = q.get_now_playing(chat_id)
    return bool(track and track.get("requested_by_id") == user_id)


def _assistant_not_joined_text(username: str) -> str:
    return (
        f"❌ **{smallcaps_title('my assistant account is not in this group')}!**\n\n"
        f"{smallcaps_title('the assistant account needs to be in the group to play music')}.\n"
        f"👉 @{username or config.ASSISTANT_USERNAME} {smallcaps_title('add it to the group, or get it to join')}.\n\n"
        f"{smallcaps_title('then run')} `/play` {smallcaps_title('again')}."
    )


ASSISTANT_FLOOD_TEXT = (
    f"⏳ {smallcaps_title('telegram has rate-limited us for a bit, try again shortly')}."
)


# ---------------------------------------------------------------------------
# Owner: /on /off — pura bot chalu/band karne ke liye global switch.
# OFF hone par bot kisi bhi message/button ka jawab nahi deta, sirf /on /off
# chalte rehte hain. DB mein persist hota hai, isliye restart ke baad bhi
# wahi status yaad rehta hai.
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("on") & OWNER_FILTER)
async def on_command(client, message: Message):
    botstate.set_enabled(True)
    await db.set_bot_status(True)
    await message.reply_text(f"✅ {smallcaps_title('bot turned on')}.")


@bot.on_message(filters.command("off") & OWNER_FILTER)
async def off_command(client, message: Message):
    botstate.set_enabled(False)
    await db.set_bot_status(False)
    await message.reply_text(
        f"🔴 {smallcaps_title('bot turned off')}.\n"
        f"{smallcaps_title('only')} `/on` {smallcaps_title('will work now')}."
    )


def _off_blocker(_, __, message: Message) -> bool:
    text = message.text or message.caption or ""
    uid = message.from_user.id if message.from_user else None
    if not botstate.is_enabled():
        # /on aur /off hamesha chalne chahiye, chahe bot OFF hi ho
        return not text.startswith(("/on", "/off"))
    if uid is not None and store.is_sudo(uid):
        return False
    if uid is not None and uid in store.blocked:
        return True
    if message.chat and message.chat.id in store.blchats:
        return True
    if store.flags.get("maintenance"):
        return True
    return False


def _off_blocker_cb(_, __, cq: CallbackQuery) -> bool:
    if not botstate.is_enabled():
        return True
    if store.is_sudo(cq.from_user.id):
        return False
    if cq.from_user.id in store.blocked:
        return True
    if cq.message and cq.message.chat and cq.message.chat.id in store.blchats:
        return True
    return bool(store.flags.get("maintenance"))


# group=-1 -> yeh handler sabse pehle chalta hai; OFF/blocked/maintenance mein
# isse aage kisi aur handler tak message/callback pahunchta hi nahi.
_maint_notice: dict = {}


@bot.on_message(filters.create(_off_blocker), group=-1)
async def _blocked_while_off(client, message: Message):
    text = message.text or ""
    if (botstate.is_enabled() and store.flags.get("maintenance") and text.startswith("/")
            and message.from_user and message.from_user.id not in store.blocked
            and message.chat.id not in store.blchats):
        now = time.monotonic()
        if now - _maint_notice.get(message.chat.id, 0) > 60:
            _maint_notice[message.chat.id] = now
            try:
                await message.reply_text(f"🛠 {smallcaps_title('bot is under maintenance, please try again later')}.")
            except Exception:
                pass
    raise StopPropagation


@bot.on_callback_query(filters.create(_off_blocker_cb), group=-1)
async def _blocked_cb_while_off(client, cq: CallbackQuery):
    await cq.answer(smallcaps_title("bot is currently unavailable"), show_alert=True)
    raise StopPropagation


def _btn(text: str, *, style: str = None, **kwargs) -> InlineKeyboardButton:
    """Telegram Bot API 9.4 colored inline button."""
    if style:
        style_map = {
            "primary": ButtonStyle.PRIMARY,
            "success": ButtonStyle.SUCCESS,
            "danger": ButtonStyle.DANGER,
        }
        return InlineKeyboardButton(
            text,
            style=style_map.get(style, ButtonStyle.PRIMARY),
            **kwargs,
        )
    # Default every inline button to Telegram Bot API 9.4 primary style.
    return InlineKeyboardButton(text, style=ButtonStyle.PRIMARY, **kwargs)


# Saare buttons ke colors green → blue → red ke chakkar mein ghoomte hain.
# Har button ka apna offset hota hai, isliye ek hi row mein alag-alag colors
# dikhte hain (screenshot jaisa) aur har tick par sab shift ho jaate hain.
_CYCLE_STYLES = ("success", "primary", "danger")


def _c(i: int, shift: int = 0) -> str:
    return _CYCLE_STYLES[(i + shift) % len(_CYCLE_STYLES)]


# Button icons — emoji nahi, screenshot jaise plain symbols. U+FE0E (text
# presentation selector) isliye lagaya hai taaki Telegram inhe emoji na banaye.
ICON_PLAY = "▷"
ICON_PAUSE = "II"
ICON_REPLAY = "↻"
ICON_SKIP = "▷|"
ICON_STOP = "□"


def _controls_keyboard(chat_id: int, elapsed_sec=None, total_sec=None, cycle_style: str = "success"):
    """Screenshot jaisa layout: progress bar → play/pause/repeat/skip/stop →
    -15s/15s+ → autoplay toggle → close. Har button ka color alag hota hai
    aur background task isko har 2s rotate karta rehta hai."""
    if cycle_style not in _CYCLE_STYLES:
        cycle_style = "success"
    base = _CYCLE_STYLES.index(cycle_style)

    rows = []
    if total_sec and total_sec > 0:
        from progress import render_button_bar
        rows.append([_btn(render_button_bar(elapsed_sec or 0, total_sec), callback_data="m_progress", style=_c(0, base))])
    rows.extend([
        [
            _btn(ICON_PLAY, callback_data="m_resume", style=_c(1, base)),
            _btn(ICON_PAUSE, callback_data="m_pause", style=_c(2, base)),
            _btn(ICON_REPLAY, callback_data="m_replay", style=_c(3, base)),
            _btn(ICON_SKIP, callback_data="m_skip", style=_c(4, base)),
            _btn(ICON_STOP, callback_data="m_stop", style=_c(5, base)),
        ],
        [
            _btn("-15s", callback_data="m_seek_back", style=_c(6, base)),
            _btn(config.REPO_BUTTON_TEXT or "ʀєᴘσ", url=config.SOURCE_URL, style=_c(8, base)),
            _btn("15s+", callback_data="m_seek_fwd", style=_c(7, base)),
        ],
    ])

    autoplay_on = q.get_autoplay(chat_id)
    rows.append([
        _btn(
            f"♫ {smallcaps_title('autoplay')}: {smallcaps_title('enabled') if autoplay_on else smallcaps_title('disabled')}",
            callback_data="m_autoplay_toggle",
            style="success" if autoplay_on else "danger",
        )
    ])
    rows.append([_btn("🗑", callback_data="m_close", style=_c(9, base))])
    return InlineKeyboardMarkup(rows)


def _start_keyboard(bot_username: str, shift: int = 0):
    """Add me | Help (color badalta rehta hai) | Updates+Support | Source."""
    return InlineKeyboardMarkup(
        [
            [
                _btn(
                    smallcaps('add me to your chat'),
                    url=f"https://t.me/{bot_username}?startgroup=true",
                    style="success",
                )
            ],
            [_btn(smallcaps('help and command'), callback_data="help_menu", style="primary")],
            [
                _btn(smallcaps('updates'), url=config.CHANNEL_URL, style="primary"),
                _btn(smallcaps('support'), url=config.SUPPORT_URL, style="success"),
            ],
            [_btn(smallcaps('source code'), url=config.SOURCE_URL, style="danger")],
        ]
    )


_HELP_BUTTONS = (
    ("admin", "help_admin", "primary"), ("auth", "help_auth", "success"), ("b-cast", "help_bcast", "primary"),
    ("play", "help_play", "success"), ("sudo", "help_sudo", "success"), ("restrict", "help_restrict", "success"),
    ("thumbnail", "help_thumbnail", "success"), ("start", "help_start", "primary"), ("autoplay", "help_autoplay", "success"),
)


def _help_keyboard(shift: int = 0):
    """3x3 category buttons + (manage | back) — fixed colors."""
    rows = []
    for r in range(3):
        rows.append([
            _btn(smallcaps_title(name), callback_data=cb, style=st)
            for name, cb, st in _HELP_BUTTONS[r * 3:r * 3 + 3]
        ])
    rows.append([
        _btn(smallcaps_title('manage'), callback_data="help_manage", style="danger"),
        _btn(smallcaps_title('vplay'), callback_data="help_vplay", style="success"),
        _btn(smallcaps_title('fplay'), callback_data="help_fplay", style="primary"),
    ])
    rows.append([
        _btn(smallcaps_title('back'), callback_data="back_to_start", style="danger"),
        _btn("▷", callback_data="help_more", style="success"),
    ])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Start/Help buttons ka color-cycle — message bhejne ke baad thodi der tak
# (CYCLE_MAX_TICKS * CYCLE_INTERVAL sec) colors badalte rehte hain. Navigate
# karne (Help/Back dabane) par purana cycle ruk jaata hai.
# ---------------------------------------------------------------------------
CYCLE_INTERVAL = 3
CYCLE_MAX_TICKS = 20
_cycle_tasks: dict = {}


def _stop_cycle(chat_id: int, msg_id: int):
    task = _cycle_tasks.pop((chat_id, msg_id), None)
    if task and not task.done():
        task.cancel()


def _start_cycle(msg, builder):
    """`builder(shift)` -> InlineKeyboardMarkup. msg ke buttons ka color rotate karta hai."""
    if msg is None:
        return
    chat_id, msg_id = msg.chat.id, msg.id
    _stop_cycle(chat_id, msg_id)

    async def _runner():
        shift = 0
        try:
            for _ in range(CYCLE_MAX_TICKS):
                await asyncio.sleep(CYCLE_INTERVAL)
                shift = (shift + 1) % len(_CYCLE_STYLES)
                try:
                    await bot.edit_message_reply_markup(chat_id, msg_id, builder(shift))
                except Exception as e:
                    if "MESSAGE_NOT_MODIFIED" in str(e):
                        continue
                    return
        except asyncio.CancelledError:
            pass
        finally:
            _cycle_tasks.pop((chat_id, msg_id), None)

    _cycle_tasks[(chat_id, msg_id)] = asyncio.create_task(_runner())


def _help_category_keyboard(cat: str = None):
    return InlineKeyboardMarkup(
        [
            [
                _btn(smallcaps_title('back'), callback_data="help_menu", style="primary"),
                _btn(smallcaps_title('home'), callback_data="back_to_start", style="danger"),
            ]
        ]
    )


# ▷ dabane par khulne wale extra pages (ping / play / shuffle / seek / song / speed)
_HELP_EXTRA_BUTTONS = (
    ("ping", "primary"), ("play", "success"), ("shuffle", "primary"),
    ("seek", "success"), ("song", "primary"), ("speed", "success"),
)


def _help_more_keyboard():
    rows = []
    for r in range(2):
        rows.append([
            _btn(smallcaps_title(name), callback_data=f"hp_{name}", style=st)
            for name, st in _HELP_EXTRA_BUTTONS[r * 3:r * 3 + 3]
        ])
    rows.append([
        _btn("◁", callback_data="help_menu", style="success"),
        _btn(smallcaps_title('back'), callback_data="back_to_start", style="success"),
    ])
    return InlineKeyboardMarkup(rows)


def _help_extra_page_keyboard():
    return InlineKeyboardMarkup([[
        _btn("◁", callback_data="help_more", style="success"),
        _btn(smallcaps_title('back'), callback_data="help_menu", style="success"),
    ]])


async def _send_welcome(chat_id: int, text: str, reply_markup, media: dict = None):
    """Diye gaye media (photo/video/gif) ke saath ya sirf text ke saath welcome bhejta hai.
    Agar owner ne /addvd se kuch set nahi kiya, to config.START_IMAGE_URL
    (agar set hai) fallback image ke roop mein use hoti hai."""
    if media:
        send_func = getattr(bot, _SEND_MEDIA_MAP_NAME.get(media["media_type"], "send_photo"))
        try:
            return await send_func(chat_id, media["file_id"], caption=text, reply_markup=reply_markup)
        except Exception as e:
            LOGGER.warning(f"Start media send fail, text fallback: {e}")
    elif config.START_IMAGE_URL:
        try:
            return await bot.send_photo(chat_id, config.START_IMAGE_URL, caption=text, reply_markup=reply_markup)
        except Exception as e:
            LOGGER.warning(f"START_IMAGE_URL send fail, text fallback: {e}")
    return await bot.send_message(chat_id, text, reply_markup=reply_markup, disable_web_page_preview=True)


CAPTION_LIMIT = 1000  # Telegram caption limit 1024 hai, thoda margin


def _plain_len(text: str) -> int:
    return len(re.sub(r"<[^>]+>", "", text))


async def _get_user_dp(user_id: int):
    """User ki profile photo download karke in-memory file deta hai (nahi hai /
    privacy band hai to None). NOTE: profile photo ka file_id seedha send_photo
    mein kaam nahi karta (MEDIA_EMPTY aata hai), isliye download+upload karte hain."""
    try:
        async for photo in bot.get_chat_photos(user_id, limit=1):
            data = await bot.download_media(photo.file_id, in_memory=True)
            if data:
                data.name = "dp.jpg"
                return data
    except Exception as e:
        LOGGER.warning(f"DP fetch fail ({user_id}): {e}")
    return None


async def _edit_body(cq_message, text: str, reply_markup):
    """Callback pe message edit karta hai — media caption ho ya plain text.
    Agar media wale message ka text caption limit se bada hai (jaise help
    pages), to purana message hata kar naya text message bhejta hai.
    Final message return karta hai."""
    has_media = bool(cq_message.photo or cq_message.video or cq_message.animation)
    if has_media and _plain_len(text) > CAPTION_LIMIT:
        chat_id = cq_message.chat.id
        _stop_cycle(chat_id, cq_message.id)
        try:
            await cq_message.delete()
        except Exception:
            pass
        return await bot.send_message(chat_id, text, reply_markup=reply_markup, disable_web_page_preview=True)
    if has_media:
        return await cq_message.edit_caption(text, reply_markup=reply_markup)
    return await cq_message.edit_text(text, reply_markup=reply_markup)


HELP_TEXT = (
    blockquote(f"<b>🔮 {smallcaps_title('explore the complete command index below')}</b>")
    + "\n\n"
    + blockquote(f"<b>• {smallcaps_title('access expert technical guidance & real-time support')}</b>")
    + "\n\n"
    + blockquote(f"<b>• {smallcaps_title('execute all commands using standard prefix')} ➜ /</b>")
)

# ---------------------------------------------------------------------------
# Help category pages — har button click par upar wala message isi text se
# edit ho jaata hai (_help_category_keyboard: Back + Home).
# NOTE: In mein se zyadatar commands abhi sirf REFERENCE ke liye hain — inka
# asli backend (queue jump/move/shuffle, broadcast modes, channel play, sudo
# list, blacklist, logs/maintenance, stats, /eval /sh, etc.) is update mein
# implement nahi kiya gaya hai (bahut bada scope hai — agla batch bata do to
# priority ke hisaab se banata hoon). `/eval` aur `/sh` jaise arbitrary
# code/shell-execution commands maine jaanbojh kar implement nahi kiye — yeh
# bot ke liye ek security backdoor ban jaate hain, chahe "owner only" hi kyun
# na ho.
# ---------------------------------------------------------------------------
HELP_CATEGORY_TEXT = {
    "help_admin": blockquote(
        "⊚ ᴀᴅᴍɪɴ ᴄᴏᴍᴍᴀɴᴅs :\n\n"
        "💮 ᴊᴜsᴛ ᴀᴅᴅ ᴄ ᴀs ᴀ ᴘʀᴇғɪx ᴛᴏ ᴛʜᴇ ᴄᴏᴍᴍᴀɴᴅs ᴛᴏ ᴄᴏɴᴛʀᴏʟ ᴄʜᴀɴɴᴇʟ sᴛʀᴇᴀᴍɪɴɢ.\n\n"
        "➻ `/pause` : ʜᴀʟᴛ ᴛʜᴇ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ sᴛʀᴇᴀᴍ.\n"
        "➻ `/resume` : ʀᴇsᴛᴀʀᴛ ᴛʜᴇ ᴘᴀᴜsᴇᴅ ᴘʟᴀʏʙᴀᴄᴋ.\n"
        "➻ `/skip` : ᴘʟᴀʏ ᴛʜᴇ ɴᴇxᴛ ᴛʀᴀᴄᴋ ɪɴ ᴛʜᴇ ǫᴜᴇᴜᴇ.\n"
        "➻ `/askip` : ᴘʟᴀʏ ᴛʜᴇ ɴᴇxᴛ ᴛʀᴀᴄᴋ ɪɴ ᴛʜᴇ ᴀᴜᴛᴏᴘʟᴀʏ ǫᴜᴇᴜᴇ.\n"
        "➻ `/stop` : ᴄᴇᴀsᴇ ᴛʜᴇ sᴛʀᴇᴀᴍ ᴀɴᴅ ᴇᴍᴘᴛʏ ǫᴜᴇᴜᴇ.\n"
        "➻ `/mute` : ᴍᴜᴛᴇ ᴘʟᴀʏʙᴀᴄᴋ ɪɴ ᴠɪᴅᴇᴏᴄʜᴀᴛ.\n"
        "➻ `/unmute` : ᴜɴᴍᴜᴛᴇ ᴘʟᴀʏʙᴀᴄᴋ ɪɴ ᴠɪᴅᴇᴏᴄʜᴀᴛ.\n"
        "(ʀᴇᴘʟʏ/ᴜsᴇʀɴᴀᴍᴇ ᴅᴇ ᴅᴏ ᴛᴏ ᴡᴏ ᴜsᴇʀ ɢʀᴏᴜᴘ ᴍᴇ ᴍᴜᴛᴇ ʜᴏɢᴀ)\n"
        "➻ `/queue` : ᴠɪᴇᴡ ᴛʜᴇ ʟɪsᴛ ᴏғ ᴜᴘᴄᴏᴍɪɴɢ ᴛʀᴀᴄᴋs.\n"
        "➻ `/jump [time]` : ᴊᴜᴍᴘ ᴛᴏ ᴀ ɢɪᴠᴇɴ ᴛɪᴍᴇ ɪɴ ᴛʀᴀᴄᴋ.\n"
        "➻ `/move [from] [to]` : ᴍᴏᴠᴇ ᴀ ǫᴜᴇᴜᴇᴅ ᴛʀᴀᴄᴋ ᴛᴏ ᴀɴᴏᴛʜᴇʀ ᴘᴏsɪᴛɪᴏɴ.\n"
        "➻ `/clear` : ᴄʟᴇᴀʀ ᴀʟʟ sᴏɴɢs ғʀᴏᴍ ǫᴜᴇᴜᴇ.\n"
        "➻ `/remove [no]` : ʀᴇᴍᴏᴠᴇ ᴀ sᴘᴇᴄɪғɪᴄ ᴛʀᴀᴄᴋ ғʀᴏᴍ ǫᴜᴇᴜᴇ.\n"
        "➻ `/loop [1-10]` : ʀᴇᴘᴇᴀᴛ ᴛʜᴇ ᴄᴜʀʀᴇɴᴛʟʏ ᴘʟᴀʏɪɴɢ sᴏɴɢ.\n"
        "➻ `/shuffle` : ʀᴀɴᴅᴏᴍɪᴢᴇ ᴛʜᴇ ǫᴜᴇᴜᴇᴅ ᴘʟᴀʏʟɪsᴛ.\n"
        "➻ `/seek [secs]` : ғᴏʀᴡᴀʀᴅ sᴇᴇᴋ ᴛᴏ ᴀ sᴘᴇᴄɪғɪᴄ ᴛɪᴍᴇ.\n"
        "➻ `/seekback [secs]` : ʀᴇᴠᴇʀsᴇ sᴇᴇᴋ ᴛᴏ ᴀ sᴘᴇᴄɪғɪᴄ ᴛɪᴍᴇ.\n"
        "➻ `/speed [0.5-2.0]` : ᴍᴏᴅɪғʏ ᴘʟᴀʏʙᴀᴄᴋ sᴘᴇᴇᴅ.\n"
        "➻ `/playmode` : ᴄᴏɴᴛʀᴏʟ ᴡʜᴏ ᴄᴀɴ ᴜsᴇ /ᴘʟᴀʏ ᴄᴍᴅ.\n"
        "➻ `/cmddelete` : ᴛᴏɢɢʟᴇ ᴀᴜᴛᴏᴍᴀᴛɪᴄ ᴅᴇʟᴇᴛɪᴏɴ ᴏғ ʙᴏᴛ ᴄᴏᴍᴍᴀɴᴅs."
        "\n\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
    ),
    "help_auth": blockquote(
        "⊚ ᴀᴜᴛʜ ᴜsᴇʀs :\n\n"
        "💮 ᴀᴜᴛʜ ᴜsᴇʀs ᴀʀᴇ ɢʀᴀɴᴛᴇᴅ ᴀᴅᴍɪɴ ᴘʀɪᴠɪʟᴇɢᴇs ᴡɪᴛʜᴏᴜᴛ ʀᴇǫᴜɪʀɪɴɢ ɢʀᴏᴜᴘ ᴀᴅᴍɪɴ sᴛᴀᴛᴜs ᴛᴏ ᴍᴀɴᴀɢᴇ sᴛʀᴇᴀᴍs.\n\n"
        "➻ `/auth [user]` : ᴀᴅᴅ ᴜsᴇʀ ᴛᴏ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ ʟɪsᴛ.\n"
        "➻ `/unauth [user]` : ʀᴇᴍᴏᴠᴇ ᴜsᴇʀ ғʀᴏᴍ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ ʟɪsᴛ.\n"
        "➻ `/authlist` : ᴅɪsᴘʟᴀʏ ᴀʟʟ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ ᴍᴇᴍʙᴇʀs."
        "\n\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
    ),
    "help_bcast": blockquote(
        "⊚ ʙʀᴏᴀᴅᴄᴀsᴛ ғᴇᴀᴛᴜʀᴇ [ᴏɴʟʏ ғᴏʀ sᴜᴅᴏᴇʀs] :\n\n"
        "`/broadcast [message or reply]` : sᴇɴᴅ ᴛᴏ ᴀʟʟ ᴄʜᴀᴛs.\n\n"
        "➻ ᴍᴏᴅᴇs :\n"
        "`-pin` : ᴩɪɴ ᴛʜᴇ ᴍᴇssᴀɢᴇ\n"
        "`-pinloud` : ᴩɪɴ + ɴᴏᴛɪғʏ ᴍᴇᴍʙᴇʀs\n"
        "`-user` : ʙʀᴏᴀᴅᴄᴀsᴛ ᴛᴏ sᴛᴀʀᴛᴇᴅ ᴜsᴇʀs\n"
        "`-assistant` : sᴇɴᴅ ᴠɪᴀ ᴀssɪsᴛᴀɴᴛ\n"
        "`-nobot` : ᴅᴏɴ'ᴛ sᴇɴᴅ ғʀᴏᴍ ʙᴏᴛ\n\n"
        "⊚ Example : `/broadcast -user -pin Testing broadcast`"
    ),
    "help_play": blockquote(
        "⊚ ᴘʟᴀʏ & ᴄʜᴀɴɴᴇʟ ᴘʟᴀʏ :\n\n"
        "➻ `/play` : sᴛᴀʀᴛ ᴀᴜᴅɪᴏ sᴛʀᴇᴀᴍɪɴɢ ɪɴ ᴄʜᴀᴛ.\n"
        "➻ `/playforce` : ɪɴsᴛᴀɴᴛ ᴘʟᴀʏ (ᴏᴠᴇʀʀɪᴅᴇs ǫᴜᴇᴜᴇ).\n"
        "➻ `/vplay` : ᴘʟᴀʏ ᴠɪᴅᴇᴏ ɪɴ ᴠᴄ (ᴀssɪsᴛᴀɴᴛ sᴄʀᴇᴇɴ sʜᴀʀᴇ).\n"
        "➻ `/fplay` : ᴀᴘɴᴀ ᴠɪᴅᴇᴏ ᴅᴍ ᴍᴇɪɴ ʙʜᴇᴊᴏ/ғᴏʀᴡᴀʀᴅ ᴋᴀʀᴏ, ᴠᴄ ᴍᴇɪɴ ᴘʟᴀʏ.\n"
        "💮 sᴀʙʜɪ ᴘʟᴀʏ ᴄᴏᴍᴍᴀɴᴅs ᴍᴇɪɴ ɴᴀᴀᴍ ᴋᴇ ʙᴀᴊᴀʏ ʏᴏᴜᴛᴜʙᴇ ʟɪɴᴋ ʙʜɪ ᴅᴇ sᴀᴋᴛᴇ ʜᴏ.\n\n"
        "⊚ ᴄʜᴀɴɴᴇʟ ᴘʟᴀʏ :\n\n"
        "➻ `/cplay` : ᴀᴜᴅɪᴏ sᴛʀᴇᴀᴍ ɪɴ ʟɪɴᴋᴇᴅ ᴄʜᴀɴɴᴇʟ.\n"
        "➻ `/cvplay` : ᴠɪᴅᴇᴏ sᴛʀᴇᴀᴍ ɪɴ ʟɪɴᴋᴇᴅ ᴄʜᴀɴɴᴇʟ.\n"
        "➻ `/cplayforce` : ғᴏʀᴄᴇ sᴛʀᴇᴀᴍ ɪɴ ʟɪɴᴋᴇᴅ ᴄʜᴀɴɴᴇʟ.\n"
        "➻ `/channelplay [id ya link]` : ᴄᴏɴɴᴇᴄᴛ ᴄʜᴀɴɴᴇʟ ᴛᴏ ᴛʜɪs ɢʀᴏᴜᴘ (ɪᴅ, @ᴜsᴇʀɴᴀᴍᴇ ʏᴀ ᴛ.ᴍᴇ ʟɪɴᴋ).\n\n"
        "⊚ ᴏᴡɴᴇʀ ᴏɴʟʏ :\n\n"
        "➻ `/vplayoff` : ᴅɪsᴀʙʟᴇ ᴠɪᴅᴇᴏ ᴘʟᴀʏ ɢʟᴏʙᴀʟʟʏ.\n"
        "➻ `/vplayon` : ᴇɴᴀʙʟᴇ ᴠɪᴅᴇᴏ ᴘʟᴀʏ ᴀɢᴀɪɴ."
        "\n\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
    ),
    "help_sudo": blockquote(
        "⊚ sʏsᴛᴇᴍ & sᴜᴅᴏ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ :\n\n"
        "💮 ᴍᴀɴᴀɢᴇ ʟᴏɢs, ᴀɴᴅ ᴀᴅᴍɪɴɪsᴛʀᴀᴛɪᴠᴇ ᴘʀɪᴠɪʟᴇɢᴇs ᴏғ ʏᴏᴜʀ ʙᴏᴛ.\n\n"
        "‣ ʙᴏᴛ ʟᴏɢs & ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ :\n\n"
        "➻ `/logs` : ɢᴇᴛ ʀᴇᴀʟ-ᴛɪᴍᴇ ʟᴏɢs ᴏғ ᴛʜᴇ ʙᴏᴛ.\n"
        "➻ `/logger` : [ᴇɴᴀʙʟᴇ/ᴅɪsᴀʙʟᴇ] ʙᴏᴛ ᴀᴄᴛɪᴠɪᴛʏ ʟᴏɢɢɪɴɢ.\n"
        "➻ `/maintenance` : [ᴇɴᴀʙʟᴇ/ᴅɪsᴀʙʟᴇ] ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ ᴍᴏᴅᴇ.\n\n"
        "⊚ ᴀᴄᴛɪᴠᴇ sᴛʀᴇᴀᴍs :\n\n"
        "➻ `/activevoice` : ᴠɪᴇᴡ ᴏɴɢᴏɪɴɢ ᴀᴜᴅɪᴏ sᴇssɪᴏɴs.\n"
        "➻ `/ac` : ᴠɪᴇᴡ ᴀʟʟ ᴄᴏᴍʙɪɴᴇᴅ ᴀᴄᴛɪᴠᴇ sᴛʀᴇᴀᴍs.\n\n"
        "‣ sᴜᴅᴏ ʟɪsᴛ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ :\n\n"
        "➻ `/sudo` : ᴀᴅᴅ ᴀ ɴᴇᴡ sᴜᴅᴏ ᴜsᴇʀ ᴛᴏ ʙᴏᴛ.\n"
        "➻ `/rmsudo` : ʀᴇᴍᴏᴠᴇ ᴀ ᴜsᴇʀ ғʀᴏᴍ sᴜᴅᴏ ʟɪsᴛ.\n"
        "➻ `/sudolist` : ᴄʜᴇᴄᴋ ᴀʟʟ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ sᴜᴅᴏ ᴜsᴇʀs.\n\n"
        "‣ ᴀssɪsᴛᴀɴᴛ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ [ᴏᴡɴᴇʀ] :\n\n"
        "➻ `/addassistant` : ᴀᴅᴅ ᴀ ɴᴇᴡ ᴀssɪsᴛᴀɴᴛ (ᴀᴘɪ ɪᴅ, ʜᴀsʜ, sᴛʀɪɴɢ sᴇssɪᴏɴ).\n"
        "➻ `/assistantlist` : ᴠɪᴇᴡ ᴀʟʟ ʀᴜɴɴɪɴɢ ᴀssɪsᴛᴀɴᴛs.\n"
        "➻ `/removeassistant [user id]` : ʀᴇᴍᴏᴠᴇ ᴀɴ ᴀssɪsᴛᴀɴᴛ.\n"
        "➻ `/resetassistant` : ᴀʟʟ ᴀssɪsᴛᴀɴᴛs ᴠᴄ sᴇ ɴɪᴋᴀʟ ᴋᴀʀ ɪᴅʟᴇ ᴋᴀʀ ᴅᴏ (ᴏᴡɴᴇʀ).\n"
        "➻ `/pic` : sᴇᴛ sᴛᴀʀᴛ ɪᴍᴀɢᴇ ғʀᴏᴍ ᴀ ᴜʀʟ.\n\n"
        "❏ ᴛʜᴇsᴇ ᴄᴏᴍᴍᴀɴᴅs ᴀʀᴇ ʜɪɢʜʟʏ sᴇɴsɪᴛɪᴠᴇ, ᴜsᴇ ᴡɪᴛʜ ᴄᴀʀᴇ."
    ),
    "help_restrict": blockquote(
        "⊚ ʙʟᴀᴄᴋʟɪsᴛ & ɢʟᴏʙᴀʟ ʙᴀɴ :\n\n"
        "💮 ʀᴇsᴛʀɪᴄᴛ sᴘᴇᴄɪғɪᴄ ᴄʜᴀᴛs ᴏʀ ᴜsᴇʀs ғʀᴏᴍ ᴜsɪɴɢ ᴛʜᴇ ʙᴏᴛ ɢʟᴏʙᴀʟʟʏ.\n\n"
        "‣ ᴄʜᴀᴛ ʙʟᴀᴄᴋʟɪsᴛ :\n\n"
        "➻ `/blacklistchat [chat id]` : ʙᴀɴ ᴀ ᴄʜᴀᴛ ғʀᴏᴍ ᴜsɪɴɢ ʙᴏᴛ.\n"
        "➻ `/whitelistchat [chat id]` : ᴜɴʙᴀɴ ᴀ ʙʟᴀᴄᴋʟɪsᴛᴇᴅ ᴄʜᴀᴛ.\n"
        "➻ `/blacklistedchat` : sʜᴏᴡ ᴀʟʟ ʙʟᴀᴄᴋʟɪsᴛᴇᴅ ɢʀᴏᴜᴘs.\n\n"
        "‣ ᴜsᴇʀ ʙʟᴏᴄᴋ :\n\n"
        "➻ `/block [username/id]` : sᴛᴏᴘ ᴜsᴇʀ ғʀᴏᴍ ᴜsɪɴɢ ʙᴏᴛ.\n"
        "➻ `/unblock [username/id]` : ᴀʟʟᴏᴡ ᴛʜᴇ ʙʟᴏᴄᴋᴇᴅ ᴜsᴇʀ.\n"
        "➻ `/blockedusers` : ᴠɪᴇᴡ ᴛʜᴇ ʟɪsᴛ ᴏғ ᴀʟʟ ʙʟᴏᴄᴋᴇᴅ ᴜsᴇʀs."
    ),
    "help_thumbnail": blockquote(
        "⊚ ᴛʜᴜᴍʙɴᴀɪʟ sᴇᴛᴛɪɴɢs :\n\n"
        "➻ `/thumb` : ᴍᴀɴᴀɢᴇ sᴛʀᴇᴀᴍ ᴠɪsᴜᴀʟ sᴇᴛᴛɪɴɢs.\n\n"
        "⊚ ᴡʜᴀᴛ ɪs ᴛʜᴜᴍʙɴᴀɪʟ ᴛᴏɢɢʟᴇ?\n\n"
        "💮 ᴛᴏɢɢʟᴇ ᴀʟʙᴜᴍ ᴀʀᴛ ᴅɪsᴘʟᴀʏ. ᴅɪsᴀʙʟɪɴɢ ɪᴛ ʀᴇᴅᴜᴄᴇs ᴅᴀᴛᴀ ʟᴏᴀᴅ ᴀɴᴅ ᴍᴀɪɴᴛᴀɪɴs ᴀ ᴍɪɴɪᴍᴀʟɪsᴛ ᴄʜᴀᴛ ʟᴏᴏᴋ.\n\n"
        "๏ ᴘᴀɴᴇʟ ᴏᴘᴛɪᴏɴs :\n\n"
        "• ᴇɴᴀʙʟᴇ : ᴅɪsᴘʟᴀʏ ᴀʀᴛᴡᴏʀᴋ ᴡɪᴛʜ sᴛʀᴇᴀᴍ ɪɴғᴏ.\n"
        "• ᴅɪsᴀʙʟᴇ : sᴇɴᴅ ᴘᴜʀᴇ ᴛᴇxᴛ-ʙᴀsᴇᴅ ᴜᴘᴅᴀᴛᴇs.\n"
        "• ᴄʟᴏsᴇ : ᴅɪsᴍɪss ᴛʜᴇ ᴄᴏɴғɪɢᴜʀᴀᴛɪᴏɴ.\n\n"
        "๏ ɴᴏᴛᴇ : sᴇᴛᴛɪɴɢs ᴀʀᴇ sᴀᴠᴇᴅ ɪɴᴅɪᴠɪᴅᴜᴀʟʟʏ ᴘᴇʀ ᴄʜᴀᴛ."
        "\n\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
    ),
    "help_start": blockquote(
        "⊚ ʙᴀsɪᴄ ᴄᴏᴍᴍᴀɴᴅs :\n\n"
        "➻ `/start` : ɪɴɪᴛɪᴀʟɪᴢᴇ ᴛʜᴇ ᴍᴜsɪᴄ sᴇʀᴠɪᴄᴇ.\n"
        "➻ `/help` : ᴀᴄᴄᴇss ᴛʜᴇ ᴄᴏᴍᴍᴀɴᴅ ɢᴜɪᴅᴇʟɪɴᴇs.\n"
        "➻ `/ping` : ᴍᴇᴀsᴜʀᴇ sʏsᴛᴇᴍ ʟᴀᴛᴇɴᴄʏ ᴀɴᴅ ᴘɪɴɢ.\n"
        "➻ `/position` : sʜᴏᴡ ᴄᴜʀʀᴇɴᴛ ᴛʀᴀᴄᴋ's ᴛɪᴍᴇsᴛᴀᴍᴘ.\n"
        "➻ `/reload` : ʀᴇғʀᴇsʜ ᴀᴅᴍɪɴ ᴅᴀᴛᴀ ᴄᴀᴄʜᴇ.\n"
        "➻ `/settings` : ᴀᴅᴊᴜsᴛ ᴄᴏɴғɪɢᴜʀᴀᴛɪᴏɴ ᴏᴘᴛɪᴏɴs.\n"
        "➻ `/id` : sʜᴏᴡ ʏᴏᴜʀ/ɢʀᴏᴜᴘ ɪᴅ.\n"
        "➻ `/bug` : ʀᴇᴘᴏʀᴛ ᴀɴ ɪssᴜᴇ ᴏʀ ᴘʀᴏʙʟᴇᴍ.\n"
        "➻ `/json` : sʜᴏᴡ ᴍᴇssᴀɢᴇ ᴊsᴏɴ sᴛʀᴜᴄᴛᴜʀᴇ.\n"
        "➻ `/sudolist` : ᴠɪᴇᴡ ᴛʜᴇ ʟɪsᴛ ᴏғ sᴜᴅᴏ ᴀᴅᴍɪɴs.\n"
        "➻ `/stats` : ᴠɪᴇᴡ ᴄᴏᴍᴘʀᴇʜᴇɴsɪᴠᴇ ʙᴏᴛ ᴍᴇᴛʀɪᴄs."
    ),
    "help_autoplay": blockquote(
        "⊚ ᴀᴜᴛᴏᴘʟᴀʏ ᴄᴏɴᴛʀᴏʟ :\n\n"
        "➻ `/autoplayon` `/autoplayoff` : ᴛᴏɢɢʟᴇ ᴛʜᴇ ᴀᴜᴛᴏᴘʟᴀʏ sᴇᴛᴛɪɴɢs.\n"
        "➻ `/askip` : ᴘʟᴀʏ ᴛʜᴇ ɴᴇxᴛ ᴛʀᴀᴄᴋ ɪɴ ᴛʜᴇ ᴀᴜᴛᴏᴘʟᴀʏ ǫᴜᴇᴜᴇ.\n\n"
        "⊚ ᴡʜᴀᴛ ɪs ᴀᴜᴛᴏᴘʟᴀʏ?\n\n"
        "💮 ᴀᴜᴛᴏᴘʟᴀʏ sᴇᴀᴍʟᴇssʟʏ ᴀᴅᴅs ʀᴇʟᴀᴛᴇᴅ ᴛʀᴀᴄᴋs ᴛᴏ ᴛʜᴇ ǫᴜᴇᴜᴇ ʙᴀsᴇᴅ ᴏɴ ʏᴏᴜʀ ᴄᴜʀʀᴇɴᴛ ᴘʟᴀʏʟɪsᴛ ғᴏʀ ɴᴏɴ-sᴛᴏᴘ ᴍᴜsɪᴄ.\n\n"
        "๏ ᴘᴀɴᴇʟ ᴏᴘᴛɪᴏɴs :\n\n"
        "• ᴇɴᴀʙʟᴇ : ᴀᴄᴛɪᴠᴀᴛᴇ sᴍᴀʀᴛ ʀᴇᴄᴏᴍᴍᴇɴᴅᴀᴛɪᴏɴs.\n"
        "• ᴅɪsᴀʙʟᴇ : ᴅᴇᴀᴄᴛɪᴠᴀᴛᴇ sᴍᴀʀᴛ ʀᴇᴄᴏᴍᴍᴇɴᴅᴀᴛɪᴏɴs.\n"
        "• ᴄʟᴏsᴇ : ᴇxɪᴛ ᴛʜᴇ ᴄᴏɴᴛʀᴏʟ ᴘᴀɴᴇʟ.\n\n"
        "๏ ɴᴏᴛᴇ : ʀᴇǫᴜɪʀᴇs ᴀᴛ ʟᴇᴀsᴛ ᴏɴᴇ ᴀᴄᴛɪᴠᴇ sᴏɴɢ ᴛᴏ ғᴜɴᴄᴛɪᴏɴ."
        "\n\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
    ),
}


HELP_CATEGORY_TEXT["help_manage"] = blockquote(
    "⊚ ɢʀᴏᴜᴘ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ :\n\n"
    "💮 ʀᴇᴘʟʏ ᴋᴀʀᴋᴇ ʏᴀ [ᴜsᴇʀɴᴀᴍᴇ/ɪᴅ] ᴅᴇᴋᴀʀ ᴅᴏɴᴏ ᴛᴀʀᴀʜ ᴄʜᴀʟᴛᴇ ʜᴀɪɴ.\n\n"
    "➻ `/promote` : ᴍᴀᴋᴇ ᴀ ᴜsᴇʀ ᴀᴅᴍɪɴ.\n"
    "➻ `/demote` : ʀᴇᴍᴏᴠᴇ ᴀᴅᴍɪɴ ʀɪɢʜᴛs.\n"
    "➻ `/ban` : ʙᴀɴ ᴀ ᴜsᴇʀ ғʀᴏᴍ ɢʀᴏᴜᴘ.\n"
    "➻ `/unban` : ᴜɴʙᴀɴ ᴀ ᴜsᴇʀ.\n"
    "➻ `/kick` : ʀᴇᴍᴏᴠᴇ ᴀ ᴜsᴇʀ (ᴄᴀɴ ʀᴇᴊᴏɪɴ).\n"
    "➻ `/mute [user]` : ᴍᴜᴛᴇ ᴀ ᴜsᴇʀ ɪɴ ɢʀᴏᴜᴘ.\n"
    "➻ `/unmute [user]` : ᴜɴᴍᴜᴛᴇ ᴀ ᴜsᴇʀ.\n\n"
    "⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
)

HELP_CATEGORY_TEXT["help_vplay"] = blockquote(
    "⊚ ᴠᴘʟᴀʏ - ᴠɪᴅᴇᴏ ɪɴ ᴠᴏɪᴄᴇ ᴄʜᴀᴛ :\n\n💮 ᴀssɪsᴛᴀɴᴛ ᴠᴄ ᴍᴇɪɴ ᴠɪᴅᴇᴏ (sᴄʀᴇᴇɴ sʜᴀʀᴇ) ᴄʜᴀʟᴀᴛᴀ ʜᴀɪ. ᴘᴇʜʟᴇ ɢʀᴏᴜᴘ ᴍᴇɪɴ ᴠᴄ sᴛᴀʀᴛ ᴋᴀʀᴏ, ᴘʜɪʀ ɴɪᴄʜᴇ ᴡᴀʟᴇ ᴄᴏᴍᴍᴀɴᴅs ᴜsᴇ ᴋᴀʀᴏ.\n\n➻ `/vplay` sᴏɴɢ ɴᴀᴍᴇ : ɢʀᴏᴜᴘ ᴠᴄ ᴍᴇɪɴ ᴠɪᴅᴇᴏ ᴘʟᴀʏ.\n   ᴇxᴀᴍᴘʟᴇ : `/vplay Kesariya`\n   ᴇxᴀᴍᴘʟᴇ : `/vplay Shape of You official video`\n   ᴇxᴀᴍᴘʟᴇ : `/vplay https://youtu.be/ebZj_nrmH-c` (ʏᴏᴜᴛᴜʙᴇ ʟɪɴᴋ)\n\n➻ `/cvplay` sᴏɴɢ ɴᴀᴍᴇ : ʟɪɴᴋᴇᴅ ᴄʜᴀɴɴᴇʟ ᴋᴇ ᴠᴄ ᴍᴇɪɴ ᴠɪᴅᴇᴏ ᴘʟᴀʏ.\n   ᴇxᴀᴍᴘʟᴇ : `/cvplay Kesariya`\n   ᴘᴇʜʟᴇ `/channelplay -100123456789` sᴇ ᴄʜᴀɴɴᴇʟ ʟɪɴᴋ ᴋᴀʀᴏ.\n\n⊚ ᴄᴏɴᴛʀᴏʟ ᴄᴏᴍᴍᴀɴᴅs (ᴠɪᴅᴇᴏ ᴘᴀʀ ʙʜɪ ᴄʜᴀʟᴛᴇ ʜᴀɪɴ) :\n\n➻ `/pause` `/resume` `/skip` `/stop` `/seek 30` `/queue`\n\n⊚ ᴏᴡɴᴇʀ ᴏɴʟʏ :\n\n➻ `/vplayoff` : ᴠɪᴅᴇᴏ ᴘʟᴀʏ ᴘᴏᴏʀᴇ ʙᴏᴛ ᴍᴇɪɴ ʙᴀɴᴅ.\n➻ `/vplayon` : ᴠɪᴅᴇᴏ ᴘʟᴀʏ ᴡᴀᴘᴀs ᴄʜᴀʟᴜ.\n\n๏ ɴᴏᴛᴇ : ᴠɪᴅᴇᴏ 360ᴘ ᴍᴇɪɴ ᴄʜᴀʟᴛᴀ ʜᴀɪ, ɪsʟɪʏᴇ ᴘʟᴀʏ ʜᴏɴᴇ ᴍᴇɪɴ ᴛʜᴏᴅᴀ ᴛɪᴍᴇ ʟᴀɢ sᴀᴋᴛᴀ ʜᴀɪ. ᴄᴏᴍᴍᴀɴᴅ ᴋᴀ ᴍsɢ ᴀᴘɴᴇ ᴀᴀᴘ ᴅᴇʟᴇᴛᴇ ʜᴏ ᴊᴀᴀᴛᴀ ʜᴀɪ.\n⚠️ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ᴄᴀɴ ᴏɴʟʏ ʙᴇ ᴜsᴇᴅ ɪɴ ɢʀᴏᴜᴘs."
)

def _sc_keep_code(text: str) -> str:
    """Text ko smallcaps karta hai, lekin `backtick` ke andar wale commands waise hi rehte hain."""
    parts = re.split(r"(`[^`]*`)", text)
    return "".join(p if p.startswith("`") else smallcaps(p) for p in parts)


HELP_CATEGORY_TEXT["help_fplay"] = blockquote(_sc_keep_code(
    "⊚ fplay - apna khud ka video vc me chalao :\n\n"
    "💮 apni marzi ka koi bhi video (gallery se ya kahi se bhi forward kiya hua) "
    "assistant screen share karke group ke vc me dikhata hai.\n\n"
    "⊚ use karne ka tarika :\n\n"
    "1️⃣ group me vc start karo aur `/fplay` likho.\n"
    "2️⃣ bot ek button dega, us par click karo — bot dm me khud video maangega (agar dm na khule to start dabao ya `/fv` likho).\n"
    "3️⃣ bot ke dm me koi bhi video bhejo ya kahi se bhi forward karo "
    "(upar \"forwarded from\" likha aayega, wo chalega).\n"
    "4️⃣ video milte hi bot assistant ke through usi group ke vc me screen share karke chala dega.\n\n"
    "⊚ example :\n\n"
    "➻ group me : `/fplay`\n"
    "➻ button dabao ➜ bot dm me video forward karo ➜ vc me play ho jayega\n\n"
    "➻ `/cfplay` : linked channel ke vc me apna video (pehle `/channelplay` se channel link karo).\n\n"
    "⊚ control commands (fplay par bhi chalte hain) :\n\n"
    "➻ `/pause` `/resume` `/skip` `/stop` `/seek 30` `/queue`\n\n"
    "⊚ owner only :\n\n"
    "➻ `/fplayoff` : fplay poore bot me band.\n"
    "➻ `/fplayon` : fplay wapas chalu.\n\n"
    "๏ note : dm me download hote waqt progress 35/100 jaisa dikhega, 100 hote hi play shuru. video 10 minute ke andar bhejna hai. ek baar me ek hi video bhejo. "
    f"max size {config.FPLAY_MAX_MB} mb. agar vc me pehle se kuch chal raha hai to ye queue me judega.\n"
    "⚠️ this command can only be used in groups."
))

_lock_help = _sc_keep_code(
    "➻ `/lock all` : group lock (sirf admin msg bhej sakenge).\n"
    "➻ `/unlock all` : group unlock (sab wapas msg bhej sakenge)."
)
HELP_CATEGORY_TEXT["help_manage"] = HELP_CATEGORY_TEXT["help_manage"].replace(
    "\n\n⚠️", "\n" + _lock_help + "\n\n⚠️", 1
)

_STY = str.maketrans({"ᴀ": "ᴧ", "ɴ": "η", "ᴏ": "σ", "ᴇ": "є"})


def _split_heading(text: str) -> str:
    """<blockquote>heading\n\nbody</blockquote> -> <b>heading</b> (quote ke bahar) + quote me body."""
    m = re.fullmatch(r"<blockquote>(.*)</blockquote>", text, flags=re.S)
    inner = m.group(1) if m else text
    head, _, body = inner.partition("\n")
    head = re.sub(r"</?b>", "", head).strip()
    body = body.lstrip("\n")
    out = f"<b>{head}</b>"
    if body:
        out += "\n\n" + blockquote(body)
    return out

HELP_CATEGORY_TEXT = {k: _split_heading(v).translate(_STY) for k, v in HELP_CATEGORY_TEXT.items()}


# ---------------------------------------------------------------------------
# ▷ extra help pages — har page ka sabse upar wala heading bold mein.
# ---------------------------------------------------------------------------
HELP_EXTRA_TEXT = {
    "ping": blockquote(
        "<b>ᴘɪɴɢ &amp; sᴛᴀᴛs :</b>\n\n"
        "`/start` : sᴛᴀʀᴛs ᴛʜᴇ ᴍᴜsɪᴄ ʙᴏᴛ.\n"
        "`/help` : ɢᴇᴛ ʜᴇʟᴩ ᴍᴇɴᴜ ᴡɪᴛʜ ᴇxᴩʟᴀɴᴀᴛɪᴏɴ ᴏғ ᴄᴏᴍᴍᴀɴᴅs.\n\n"
        "`/ping` : sʜᴏᴡs ᴛʜᴇ ᴩɪɴɢ ᴀɴᴅ sʏsᴛᴇᴍ sᴛᴀᴛs ᴏғ ᴛʜᴇ ʙᴏᴛ.\n\n"
        "`/stats` : sʜᴏᴡs ᴛʜᴇ ᴏᴠᴇʀᴀʟʟ sᴛᴀᴛs ᴏғ ᴛʜᴇ ʙᴏᴛ."
    ),
    "play": blockquote(
        "<b>⊚ ʙᴏᴛ ᴘʟᴀʏ ʙᴜᴛᴛᴏɴ ᴅᴇᴛᴀɪʟs :</b>\n\n"
        "💮 ᴍᴀɴᴀɢᴇ ʏᴏᴜʀ ᴍᴜsɪᴄ ᴘʟᴀʏʙᴀᴄᴋ ᴅɪʀᴇᴄᴛʟʏ ᴛʜʀᴏᴜɢʜ ɪɴʟɪɴᴇ ʙᴜᴛᴛᴏɴs ᴡɪᴛʜ ᴇᴀsᴇ.\n\n"
        "➻ ᴘʟᴀʏʙᴀᴄᴋ ᴄᴏɴᴛʀᴏʟs :\n"
        "➻ ▷ : ʀᴇsᴜᴍᴇ ᴛʜᴇ ᴘᴀᴜsᴇᴅ sᴛʀᴇᴀᴍ.\n"
        "➻ ɪɪ : ᴘᴀᴜsᴇ ᴛʜᴇ ᴏɴɢᴏɪɴɢ sᴛʀᴇᴀᴍ.\n"
        "➻ ↻ : ʀᴇᴘʟᴀʏ ᴛʜᴇ ᴄᴜʀʀᴇɴᴛ sᴏɴɢ ғʀᴏᴍ sᴛᴀʀᴛ.\n"
        "➻ ‣‣ɪ : sᴋɪᴘ ᴛʜᴇ ᴄᴜʀʀᴇɴᴛ ᴛʀᴀᴄᴋ ᴀɴᴅ ᴘʟᴀʏ ɴᴇxᴛ.\n"
        "➻ ▢ : sᴛᴏᴘ ᴛʜᴇ ᴘʟᴀʏʙᴀᴄᴋ ᴀɴᴅ ᴄʟᴇᴀʀ ǫᴜᴇᴜᴇ.\n\n"
        "➻ sᴇᴇᴋ ᴀɴᴅ ɴᴀᴠɪɢᴀᴛɪᴏɴ :\n"
        "➻ -15ˢ : sᴇᴇᴋ ʙᴀᴄᴋᴡᴀʀᴅ ʙʏ 15 sᴇᴄᴏɴᴅs.\n"
        "➻ 15ˢ+ : sᴇᴇᴋ ғᴏʀᴡᴀʀᴅ ʙʏ 15 sᴇᴄᴏɴᴅs.\n\n"
        "❏ ᴀʟʟ ʙᴜᴛᴛᴏɴs ᴏɴʟʏ ғᴏʀ ɢʀᴏᴜᴘ ᴀᴅᴍɪɴs."
    ),
    "shuffle": blockquote(
        "<b>sʜᴜғғʟᴇ ǫᴜᴇᴜᴇ :</b>\n\n"
        "`/shuffle` : sʜᴜғғʟᴇ's ᴛʜᴇ ǫᴜᴇᴜᴇ.\n"
        "`/queue` : sʜᴏᴡs ᴛʜᴇ sʜᴜғғʟᴇᴅ ǫᴜᴇᴜᴇ."
    ),
    "seek": blockquote(
        "<b>sᴇᴇᴋ sᴛʀᴇᴀᴍ :</b>\n\n"
        "`/seek [ᴅᴜʀᴀᴛɪᴏɴ ɪɴ sᴇᴄᴏɴᴅs]` : sᴇᴇᴋ ᴛʜᴇ sᴛʀᴇᴀᴍ ᴛᴏ ᴛʜᴇ ɢɪᴠᴇɴ ᴅᴜʀᴀᴛɪᴏɴ.\n"
        "`/seekback [ᴅᴜʀᴀᴛɪᴏɴ ɪɴ sᴇᴄᴏɴᴅs]` : ʙᴀᴄᴋᴡᴀʀᴅ sᴇᴇᴋ ᴛʜᴇ sᴛʀᴇᴀᴍ ᴛᴏ ᴛʜᴇ ɢɪᴠᴇɴ ᴅᴜʀᴀᴛɪᴏɴ."
    ),
    "song": blockquote(
        "<b>sᴏɴɢ ᴅᴏᴡɴʟᴏᴀᴅ :</b>\n\n"
        "`/song [sᴏɴɢ ɴᴀᴍᴇ/ʏᴛ ᴜʀʟ]` : ᴅᴏᴡɴʟᴏᴀᴅ ᴀɴʏ ᴛʀᴀᴄᴋ ғʀᴏᴍ ʏᴏᴜᴛᴜʙᴇ ɪɴ ᴍᴘ3 ᴏʀ ᴍᴘ4 ғᴏʀᴍᴀᴛs."
    ),
    "speed": blockquote(
        "<b>sᴘᴇᴇᴅ ᴄᴏᴍᴍᴀɴᴅs :</b>\n\n"
        "ʏᴏᴜ ᴄᴀɴ ᴄᴏɴᴛʀᴏʟ ᴛʜᴇ ᴘʟᴀʏʙᴀᴄᴋ sᴘᴇᴇᴅ ᴏғ ᴛʜᴇ ᴏɴɢᴏɪɴɢ sᴛʀᴇᴀᴍ. [ᴀᴅᴍɪɴs ᴏɴʟʏ]\n\n"
        "`/speed` or `/playback` : ғᴏʀ ᴀᴅᴊᴜsᴛɪɴɢ ᴛʜᴇ ᴀᴜᴅɪᴏ ᴘʟᴀʏʙᴀᴄᴋ sᴘᴇᴇᴅ ɪɴ ɢʀᴏᴜᴘ.\n"
        "`/cspeed` or `/cplayback` : ғᴏʀ ᴀᴅᴊᴜsᴛɪɴɢ ᴛʜᴇ ᴀᴜᴅɪᴏ ᴘʟᴀʏʙᴀᴄᴋ sᴘᴇᴇᴅ ɪɴ ᴄʜᴀɴɴᴇʟ."
    ),
}
HELP_EXTRA_TEXT = {k: _split_heading(v).translate(_STY) for k, v in HELP_EXTRA_TEXT.items()}


def _welcome_text(user_name: str, user_id: int, bot_name: str, bot_username: str) -> str:
    user_tag = f'<a href="tg://user?id={user_id}">{esc(smallcaps_title(user_name))}</a>'
    bot_tag = f'<a href="https://t.me/{bot_username}"> 𝘼𝙣𝙖𝙣𝙮𝙖 ✘ 𝙈𝙪𝙨𝙞𝙘 </a>'

    greeting = blockquote(f"<b>💐 Gʀєєᴛɪηɢs {user_tag} 🥀</b>")
    details = blockquote(
        "<b>🎶 ⊚ ᴛʜɪs ɪs ˹ᴀɴᴀɴʏᴀ ᴍᴜꜱɪᴄ˼ 🎧 🎶\n"
        "➻ ᴍᴀɢɪᴄᴀʟ ᴍᴜsɪᴄ • sɪʟᴇɴᴛ ғᴇᴇʟs • ᴘᴜʀᴇ ᴠɪʙᴇs 🎶\n"
        "🎋 Cʟɪᴄᴋ Hєʟᴩ Tσ Sєє Aʟʟ Aᴠᴧɪʟᴧʙʟє Cσϻϻᴧηᴅs.</b>"
    )
    return f"{greeting}\n\n{details}"


_START_REACTIONS = ["🔥", "🥰", "😍", "🎉", "🤩", "⚡", "💯", "😘", "💘", "🦄", "😎", "🏆", "🤗", "🫡", "👏", "💋"]


async def _react_start(message: Message):
    """User ke /start message par random reaction lagata hai (fail ho to chup-chaap skip)."""
    emoji = random.choice(_START_REACTIONS)
    try:
        await bot.send_reaction(message.chat.id, message.id, emoji)
    except Exception as e:
        LOGGER.warning(f"/start reaction fail ({emoji}): {e}")


# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("start"))
async def start_cmd(client, message: Message):
    # /fplay button se aaya deep link: /start fplay_<chat_id> (sirf bot ke DM me)
    if message.chat.id > 0 and len(message.command) > 1:
        arg = message.command[1]
        if arg.startswith("fplay_"):
            return await _fplay_deeplink(message, arg[len("fplay_"):])
        if arg.startswith("fv_"):
            return await _fplay_deeplink(message, arg[len("fv_"):])
        if arg == "fv":
            return await _fplay_deeplink(message, "")

    await db.add_user(message.from_user.id)
    me = await bot.get_me()

    # Ab group aur private dono jagah wahi ek greeting-style start message
    # jaata hai (purana alag "group start" wala version hata diya gaya hai).
    text = _welcome_text(message.from_user.first_name, message.from_user.id, me.first_name, me.username)

    if message.chat.type != "private":
        await db.add_chat(message.chat.id)
        media = await db.get_group_start_media()
    else:
        # DM mein start karne wale ki apni profile photo ke saath welcome jaata
        # hai. DP nahi hai/hidden hai to owner ka /addvd media (ya default) use hota hai.
        dp = await _get_user_dp(message.from_user.id)
        media = {"file_id": dp, "media_type": "photo"} if dp else await db.get_start_media()

    await _send_welcome(message.chat.id, text, _start_keyboard(me.username), media)

    # User ke /start msg par random mast reaction (msg ab delete nahi hota,
    # taaki reaction dikhe).
    await _react_start(message)

    # Owner ko batao ki kisne bot use kiya (private chat mein)
    if message.chat.type == "private" and config.OWNER_ID and message.from_user.id != config.OWNER_ID:
        try:
            await bot.send_message(
                config.OWNER_ID,
                f"👤 {smallcaps_title('bot used by')}:\n"
                f"{smallcaps_title('name')}: {message.from_user.first_name}\n"
                f"{smallcaps_title('username')}: @{message.from_user.username}\n"
                f"{smallcaps_title('id')}: `{message.from_user.id}`",
            )
        except Exception as e:
            LOGGER.warning(f"Owner notify fail: {e}")


@bot.on_message(filters.command("help"))
async def help_cmd(client, message: Message):
    await message.reply_text(HELP_TEXT, reply_markup=_help_keyboard(), disable_web_page_preview=True)


@bot.on_callback_query(filters.regex("^help_menu$"))
async def help_menu_cb(client, cq: CallbackQuery):
    await cq.answer()
    _stop_cycle(cq.message.chat.id, cq.message.id)
    await _edit_body(cq.message, HELP_TEXT, _help_keyboard())


@bot.on_callback_query(filters.regex("^help_(admin|auth|bcast|play|sudo|restrict|thumbnail|start|autoplay|manage|vplay|fplay)$"))
async def help_category_cb(client, cq: CallbackQuery):
    await cq.answer()
    text = HELP_CATEGORY_TEXT.get(cq.data)
    if not text:
        return
    _stop_cycle(cq.message.chat.id, cq.message.id)
    await _edit_body(cq.message, text, _help_category_keyboard())


@bot.on_callback_query(filters.regex("^help_more$"))
async def help_more_cb(client, cq: CallbackQuery):
    """Main help ka ▷ button — Ping/Play/Shuffle/Seek/Song/Speed buttons wala menu."""
    await cq.answer()
    _stop_cycle(cq.message.chat.id, cq.message.id)
    await _edit_body(cq.message, HELP_TEXT, _help_more_keyboard())


@bot.on_callback_query(filters.regex(r"^hp_(ping|play|shuffle|seek|song|speed)$"))
async def help_extra_page_cb(client, cq: CallbackQuery):
    await cq.answer()
    text = HELP_EXTRA_TEXT.get(cq.data[len("hp_"):])
    if not text:
        return
    _stop_cycle(cq.message.chat.id, cq.message.id)
    await _edit_body(cq.message, text, _help_extra_page_keyboard())


@bot.on_callback_query(filters.regex("^back_to_start$"))
async def back_to_start_cb(client, cq: CallbackQuery):
    await cq.answer()
    me = await bot.get_me()
    text = _welcome_text(cq.from_user.first_name, cq.from_user.id, me.first_name, me.username)
    msg = cq.message
    _stop_cycle(msg.chat.id, msg.id)
    has_media = bool(msg.photo or msg.video or msg.animation)

    if has_media:
        await _edit_body(msg, text, _start_keyboard(me.username))
    elif msg.chat.type == "private":
        # Help page text message tha (media nahi) — welcome ko DP ke saath dobara bhejo
        dp = await _get_user_dp(cq.from_user.id)
        media = {"file_id": dp, "media_type": "photo"} if dp else await db.get_start_media()
        try:
            await msg.delete()
        except Exception:
            pass
        await _send_welcome(msg.chat.id, text, _start_keyboard(me.username), media)
    else:
        await _edit_body(msg, text, _start_keyboard(me.username))


# ---------------------------------------------------------------------------
# Bot ko group mein add kiya jaana
# ---------------------------------------------------------------------------
@bot.on_message(filters.new_chat_members)
async def added_to_group(client, message: Message):
    me = await bot.get_me()
    if not any(u.id == me.id for u in message.new_chat_members):
        return

    await db.add_chat(message.chat.id)
    adder = message.from_user.first_name if message.from_user else "there"
    bot_tag = f"[{fancy_italic(me.first_name)}](https://t.me/{me.username})"

    await message.reply_text(
        f"❖ {smallcaps_title('hey')} {adder}..!! 🥀\n"
        f"» {smallcaps_title('thanks for adding')} {bot_tag}!\n\n"
        f"» {bot_tag} {smallcaps_title('can now play songs in this chat')}.\n\n"
        f"⌾ {smallcaps_title('play music')} : /play\n"
        f"⌾ {smallcaps_title('help & cmds')} : /help\n\n"
        f"{FOOTER_LINE}",
        reply_markup=_start_keyboard(me.username),
        disable_web_page_preview=True,
    )


# ---------------------------------------------------------------------------
# /play — private chat mein bheja gaya to bata do ki yeh group command hai
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("play") & filters.private)
async def play_private_command(client, message: Message):
    me = await bot.get_me()
    await message.reply_text(
        f"❌ {smallcaps_title('this is a group command')}!\n\n"
        f"» {smallcaps_title('add me to your group, start the voice chat there and turn the vc live on, then use')} "
        f"`/play` {smallcaps_title('in the group')}.",
        reply_markup=_start_keyboard(me.username),
        disable_web_page_preview=True,
    )


# ---------------------------------------------------------------------------
# /play — sabke liye khula hai
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("play") & filters.group)
async def play_command(client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text(
            f"❌ {smallcaps_title('give me a song name too')}!\nExample: `/play Shape of You`"
        )
    await _do_play(message, message.text.split(None, 1)[1])


def vplay_enabled() -> bool:
    """Owner ke /vplayoff se band, /vplayon se chalu (DB mein persist hota hai)."""
    return not store.flags.get("vplay_off", False)


def autoplay_allowed() -> bool:
    """Owner ke /autoglobaloff se autoplay sabke liye band, /autoglobalon se wapas allowed."""
    return not store.flags.get("autoplay_global_off", False)


def fplay_enabled() -> bool:
    """Owner ke /fplayoff se band, /fplayon se chalu (DB mein persist hota hai).
    /vplayoff se alag switch hai."""
    return not store.flags.get("fplay_off", False)


class _ProcStatus:
    """Ek hi text message: "Searching for..." -> "Downloading song ..." (edit hota rehta hai).
    Koi emoji/sticker frame nahi. edit_text/delete se pehle background title-task rok deta hai,
    taaki baad me aaya title final msg na badle."""

    def __init__(self, msg: Message):
        self._msg = msg
        self._task = None

    def attach(self, task):
        self._task = task

    async def _stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass

    async def edit_plain(self, text: str):
        """Plain text edit (parse mode off) — title me koi bhi symbol ho tab bhi safe."""
        return await self._msg.edit_text(text, parse_mode=ParseMode.DISABLED)

    async def edit_text(self, *a, **k):
        await self._stop()
        return await self._msg.edit_text(*a, **k)

    async def delete(self):
        await self._stop()
        try:
            return await self._msg.delete()
        except Exception:
            return None


def _short_title(title: str) -> str:
    """'Aayi Nai | Stree 2 | ...' -> 'Aayi Nai' (pehla hissa)."""
    parts = [x.strip() for x in str(title or "").split("|") if x.strip()]
    return parts[0] if parts else "Unknown"


def _downloading_text(title: str, video: bool = False) -> str:
    kind = "ᴠɪᴅєσ" if video else "sσηɢ"
    return f'📥 ᴅσᴡηʟσᴧᴅɪηɢ {kind} "{title}"'


async def _send_processing(chat_id: int, query: str) -> "_ProcStatus":
    """🔍🎶 Searching for: <gaane ka naam>... ⚡✨  (sirf text, koi sticker/emoji frames nahi)"""
    q_text = " ".join(str(query).split())
    if len(q_text) > 80:
        q_text = q_text[:77] + "..."
    msg = await bot.send_message(
        chat_id, f"🔍🎶 Searching for: {q_text}... ⚡✨", parse_mode=ParseMode.DISABLED
    )
    return _ProcStatus(msg)


async def _do_play(message: Message, query: str, force: bool = False, target_chat: int = None,
                   video: bool = False):
    """/play /playforce /cplay /cplayforce /vplay /cvplay sab yahi use karte hain.
    target_chat = channel id (cplay/cvplay) — warna isi group mein play hota hai.
    video=True -> audio ki jagah video (assistant screen share) chalta hai."""
    notify = message.chat.id                 # status/error messages yahin jaate hain
    chat_id = target_chat or notify          # VC + queue + Now Playing card yahin
    requester = message.from_user.first_name if message.from_user else "Someone"
    requester_id = message.from_user.id if message.from_user else None

    # /playmode: sirf admins -> normal member /play nahi chala sakta
    if (store.get_setting(notify, "playmode", "everyone") == "admins"
            and requester_id and not await _is_group_admin(bot, notify, requester_id)):
        return await message.reply_text(
            f"🔒 {smallcaps_title('only admins can use play in this chat right now')}."
        )

    # User ka /play command wala msg turant delete — taaki kisi aur group
    # member ko pata na chale isne kaunsa gaana request kiya tha.
    try:
        await message.delete()
    except Exception as e:
        LOGGER.warning(f"Play command msg delete fail: {e}")

    # Owner ne /vplayoff kiya ho to video play kahin bhi nahi chalega
    if video and not vplay_enabled():
        return await bot.send_message(
            notify, f"🔴 {smallcaps_title('video play is currently disabled by the owner')}."
        )

    # Khali (idle) assistant chuno — jo kisi aur group mein baj raha ho use skip karke
    # agla free assistant is group ko milta hai.
    asst = pool.pick_for_chat(chat_id)
    joined, reason = await ensure_assistant_in_chat(chat_id, asst.client)
    if not joined:
        if not q.is_playing(chat_id):
            pool.release(chat_id)
        if reason == "flood_wait":
            return await bot.send_message(notify, ASSISTANT_FLOOD_TEXT)
        return await bot.send_message(notify, _assistant_not_joined_text(asst.username))

    status = await _send_processing(notify, query)

    track = await resolve_track(query)  # naam ho ya YouTube link — dono chalenge
    if not track:
        if not q.is_playing(chat_id):
            pool.release(chat_id)
        return await status.edit_text(f"❌ {smallcaps_title('could not find anything, try a different name')}.")

    # Ab isi message ko edit karke "Downloading song ..." dikhao; yt-dlp se saaf title
    # mil jaye to download chalte-chalte wahi title laga do.
    shown_title = _short_title(track["title"])
    try:
        await status.edit_plain(_downloading_text(shown_title, video))
    except Exception:
        pass

    async def _upgrade_title():
        t = await fetch_clean_title(track["id"])
        if t and t != shown_title:
            try:
                await status.edit_plain(_downloading_text(t, video))
            except Exception:
                pass

    status.attach(asyncio.create_task(_upgrade_title()))

    try:
        stream_url = await (get_video_path if video else get_stream_url)(track["id"])
    except Exception as e:
        LOGGER.error(f"Stream URL error: {e}")
        if not q.is_playing(chat_id):
            pool.release(chat_id)
        return await status.edit_text(
            f"❌ {smallcaps_title('could not load this track, try again shortly or send another song')}."
        )

    track["stream_url"] = stream_url
    track["video"] = video
    track["requested_by"] = requester
    track["requested_by_id"] = requester_id

    # Agar pehle se kuch baj raha hai
    if q.is_playing(chat_id):
        if force:
            # /playforce — queue ke aage daalo aur turant isi par jump
            q.get_queue(chat_id).insert(0, track)
            await status.delete()
            return await _play_next_or_autoplay(chat_id)

        position = q.push(chat_id, track)
        await status.delete()
        queue_title = track["title"].split("|")
        queue_main = smallcaps_title(esc(queue_title[0].strip()))
        queue_lines = [f"╰┈➤ {smallcaps_title(esc(x.strip()))}" for x in queue_title[1:] if x.strip()]
        requester_tag = f"[{smallcaps_title(requester)}](tg://user?id={requester_id})"

        header = blockquote(f"❖ {smallcaps_title('queued to play')}..!! ✦")
        body_lines = [f"» 『 #{position} • {queue_main} 』"] + queue_lines
        body = expandable_blockquote("\n".join(body_lines))
        meta = expandable_blockquote(
            f"⌾ {smallcaps_title('duration')} : {esc(track['duration'])}\n"
            f"⌾ {smallcaps_title('requested by')} : {requester_tag}"
        )
        queue_text = f"{header}\n\n{body}\n\n{meta}"

        await bot.send_message(
            notify,
            queue_text,
            reply_markup=InlineKeyboardMarkup([[
                _btn(smallcaps_title('add me to your chat'),
                     url=f"https://t.me/{(await bot.get_me()).username}?startgroup=true", style="success")
            ]]),
            disable_web_page_preview=True,
        )
        return

    await status.delete()
    await _start_playing(chat_id, track)


async def _start_playing(chat_id: int, track: dict):
    """VC join/change karke track play karta hai aur Now Playing card bhejta hai.
    (User ka original /play msg turant delete ho jaata hai, isliye yahan
    reply ke bajaye seedha chat_id par bheja jaata hai.)"""
    try:
        try:
            await _call(chat_id).join_group_call(chat_id, await _piped(chat_id, track))
        except NoActiveGroupCall:
            # Koi voice chat live nahi hai — manually maangne ke bajaye khud
            # shuru karne ki koshish karte hain, phir dobara join try karo.
            started = await _auto_start_group_call(chat_id)
            if started:
                await asyncio.sleep(1.5)
                try:
                    await _call(chat_id).join_group_call(chat_id, await _piped(chat_id, track))
                    started = "joined"
                except Exception as e3:
                    LOGGER.warning(f"Auto-start ke baad join fail: {e3}")
                    started = False

            if started != "joined":
                return await bot.send_message(
                    chat_id,
                    f"❌ **{smallcaps_title('voice chat is not active')}!**\n\n"
                    f"{smallcaps_title('start a voice chat in the group first')}:\n"
                    "Group Settings → Voice Chat → Start Voice Chat\n\n"
                    f"{smallcaps_title('then send')} `/play` {smallcaps_title('again')}.",
                )
        except Exception as e:
            LOGGER.warning(f"join_group_call fail: {e!r}", exc_info=True)
            if _is_peer_error(e):
                await _refresh_assistant_peers(chat_id)
            try:
                await _call(chat_id).change_stream(chat_id, await _piped(chat_id, track))
            except Exception as e2:
                LOGGER.error(f"Play error: {e2!r}", exc_info=True)
                return await bot.send_message(
                    chat_id,
                    f"❌ **{smallcaps_title('could not play it')}**\n\n"
                    f"{smallcaps_title('check whether the voice chat is active, then try again')}.",
                )

        q.set_now_playing(chat_id, track)
        q.remember_played(chat_id, track.get("id"))
        _a = pool.get_for_chat(chat_id)
        asyncio.create_task(store.log_event(
            f"🎵 Now playing in {chat_id}: {track.get('title')} | by {track.get('requested_by')} | assistant: {_a.name}"
        ))
        await _send_now_playing(chat_id, track)

    except Exception as e:
        LOGGER.error(f"_start_playing fatal error: {e}")
        await bot.send_message(chat_id, f"❌ {smallcaps_title('something went wrong, try again')}.")


def _now_playing_caption(track: dict) -> str:
    parts = [x.strip() for x in str(track.get("title", "")).split("|") if x.strip()]
    main_title = smallcaps_title(esc(parts[0])) if parts else smallcaps_title("unknown")
    song_lines = [f"» 『 {main_title} 』"]
    for part in parts[1:]:
        song_lines.append(f"╰┈➤ {smallcaps_title(esc(part))}")

    requester = track.get("requested_by", "Unknown")
    requester_id = track.get("requested_by_id")
    if requester_id:
        requester_tag = f"[{smallcaps_title(requester)}](tg://user?id={requester_id})"
    else:
        requester_tag = smallcaps_title(requester)

    header = blockquote(f"❖ {smallcaps_title('now playing')}..!! ✦")
    body = expandable_blockquote("\n".join(song_lines))
    meta = expandable_blockquote(
        f"⌾ {smallcaps_title('duration')} : {esc(track.get('duration', '0:00'))}\n"
        f"⌾ {smallcaps_title('by')} : {requester_tag}"
        + (f"\n⌾ {smallcaps_title('type')} : 🎬 {smallcaps_title('video')}" if track.get("video") else "")
    )
    return f"{header}\n\n{body}\n\n{meta}"


async def _send_now_playing(chat_id: int, track: dict, message: Message = None, edit_message: Message = None):
    """
    Now Playing card bhejta hai. Agar `edit_message` diya gaya hai (jaise skip
    button se), to naya message bhejne/purana delete karne ke bajaye wahi
    message in-place update ho jaata hai — isse card kabhi "gayab" nahi hota,
    bas apne aap refresh ho jaata hai.
    """
    caption = _now_playing_caption(track)
    thumb_on = store.get_setting(chat_id, "thumb", True)
    card = await generate_now_playing_card(track.get("thumbnail"), track["title"], track["duration"]) if thumb_on else None
    total_sec = duration_to_seconds(track.get("duration"))
    markup = _controls_keyboard(chat_id, 0, total_sec, "success")
    media = (card or track.get("thumbnail")) if thumb_on else None

    sent = None

    if edit_message is not None:
        try:
            if media:
                sent = await edit_message.edit_media(InputMediaPhoto(media, caption=caption), reply_markup=markup)
            else:
                sent = await edit_message.edit_text(caption, reply_markup=markup)
        except Exception as e:
            LOGGER.warning(f"Now playing in-place edit fail, naya message bhej rahe hain: {e}")

    if sent is None:
        try:
            if media:
                sent = await bot.send_photo(chat_id, media, caption=caption, reply_markup=markup)
            elif message is not None:
                sent = await message.reply_text(caption, reply_markup=markup, disable_web_page_preview=True)
            else:
                sent = await bot.send_message(chat_id, caption, reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:
            LOGGER.warning(f"Now playing card send fail: {e}")
            if message is not None:
                sent = await message.reply_text(caption, reply_markup=markup, disable_web_page_preview=True)
            else:
                sent = await bot.send_message(chat_id, caption, reply_markup=markup, disable_web_page_preview=True)

    # 🎚️ Live progress bar shuru — gaana ke saath 00:00 se duration tak khud
    # aage badhta rahega (button ke andar), jaise screenshot mein dikha tha.
    if sent is not None:
        total_sec = duration_to_seconds(track.get("duration"))
        progress.start(chat_id, track["id"])
        progress.start_updater(
            chat_id, sent,
            lambda: _now_playing_caption(track),
            lambda el, tot, style: _controls_keyboard(chat_id, el, tot, style),
            track["id"], total_sec,
        )

    return sent


# ---------------------------------------------------------------------------
# Har "/" command ka user msg delete (handler chalne ke BAAD, isliye reply me dikkat nahi).
# /start ko chhod rakha hai taaki uspe random reaction dikh sake.
# ---------------------------------------------------------------------------
def _own_slash_cmd(_, client, message: Message) -> bool:
    text = message.text or message.caption or ""
    if len(text) < 2 or not text.startswith("/"):
        return False
    first = text.split(None, 1)[0][1:]
    name, _, target = first.partition("@")
    if name.lower() == "start":
        return False
    if target:  # /cmd@kisi_aur_bot -> usko mat chhedo
        me = getattr(client, "me", None)
        return target.lower() == (getattr(me, "username", "") or "").lower()
    return True


@bot.on_message(filters.create(_own_slash_cmd), group=99)
async def auto_delete_command_msg(client, message: Message):
    try:
        await message.delete()
    except Exception:
        pass  # delete ka right na ho to chup-chaap skip


# ---------------------------------------------------------------------------
# Stream khatam hone par queue se agla gaana
# ---------------------------------------------------------------------------
# chat_id -> (video_id, retry_count) — gaana beech mein hi ruk jaaye to wahin se
# dobara chalane ki koshish (assistant ke "join karke nikal jaane" wali problem).
_early_end: dict = {}


_end_inflight: set = set()
_end_last: dict = {}


async def on_stream_end(client, update):
    """Video (vplay/fplay) me audio aur video dono stream ke end events aate hain, jisse
    agla gaana do baar fetch hota tha. Ek chat ke liye ek hi end event process hota hai
    (chal raha ho ya abhi-abhi hua ho to doosra ignore)."""
    chat_id = update.chat_id
    if chat_id in _end_inflight or time.monotonic() - _end_last.get(chat_id, 0.0) < 4.0:
        return
    _end_inflight.add(chat_id)
    try:
        await _on_stream_end_inner(chat_id)
    finally:
        _end_inflight.discard(chat_id)
        _end_last[chat_id] = time.monotonic()


async def _on_stream_end_inner(chat_id: int):
    track = q.get_now_playing(chat_id)

    if track:
        # /loop — gaana dobara chalao jab tak loop count bacha hai
        loops_left = q.get_loop(chat_id)
        if loops_left > 0:
            q.set_loop(chat_id, loops_left - 1)
            try:
                await _call(chat_id).change_stream(chat_id, await _piped(chat_id, track))
                progress.replay(chat_id)
                _early_end.pop(chat_id, None)
                return
            except Exception as e:
                LOGGER.warning(f"Loop replay fail: {e!r}")

        total = duration_to_seconds(track.get("duration"))
        el = progress.elapsed(chat_id)
        LOGGER.info(f"Stream end: chat={chat_id} elapsed={int(el)}s total={total}s")

        vid = track.get("id")
        rec = _early_end.get(chat_id)
        tries = rec[1] if rec and rec[0] == vid else 0

        # Gaana abhi poora nahi hua (kam se kam 10s baaki) -> stream beech mein
        # ruk gayi. VC chhodne ya agle gaane par jaane ke bajaye wahin se resume.
        # (speed != 1x par duration alag hoti hai, isliye tab yeh guard off rehta hai.)
        if (total > 20 and 2 < el < total - 10 and tries < 3
                and q.get_state(chat_id) != "paused" and q.get_speed(chat_id) == 1.0):
            _early_end[chat_id] = (vid, tries + 1)
            try:
                await _call(chat_id).change_stream(chat_id, await _piped(chat_id, track, el))
                LOGGER.info(f"Stream early-end recover try {tries + 1} at {int(el)}s")
                return
            except Exception as e:
                LOGGER.warning(f"Early-end recover fail: {e!r}")

    _early_end.pop(chat_id, None)
    await _play_next_or_autoplay(chat_id, silent_empty=True)


# Har assistant (PyTgCalls) par yahi handler lagta hai
pool.set_stream_end_handler(on_stream_end)


async def on_vc_closed(client, update):
    """VC admin ne end kar diya / assistant ko VC se kick kar diya (song stop kiye bina) —
    us group ka queue/progress saaf aur assistant wapas idle."""
    chat_id = getattr(update, "chat_id", update)
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return
    LOGGER.info(f"VC closed/kicked: chat={chat_id} -> assistant reset")
    try:
        progress.clear(chat_id)
    except Exception:
        pass
    q.clear(chat_id)
    pool.release(chat_id)
    _end_inflight.discard(chat_id)


pool.set_close_handler(on_vc_closed)


# ---------------------------------------------------------------------------
# /skip /pause /resume /stop — sirf group admin/owner
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("skip") & filters.group)
async def skip_command(client, message: Message):
    if not await _can_control(client, message.chat.id, message.from_user.id):
        return await message.reply_text(NOT_YOUR_REQUEST_TEXT)
    await _play_next_or_autoplay(message.chat.id, reply_message=message)


@bot.on_message(filters.command("pause") & filters.group)
async def pause_command(client, message: Message):
    if not await _can_control(client, message.chat.id, message.from_user.id):
        return await message.reply_text(NOT_YOUR_REQUEST_TEXT)
    try:
        await _call(message.chat.id).pause_stream(message.chat.id)
        q.set_state(message.chat.id, "paused")
        progress.pause(message.chat.id)
        await message.reply_text(f"⏸ {smallcaps_title('paused')}.")
    except Exception as e:
        await message.reply_text(f"❌ {e}")


@bot.on_message(filters.command("resume") & filters.group)
async def resume_command(client, message: Message):
    if not await _can_control(client, message.chat.id, message.from_user.id):
        return await message.reply_text(NOT_YOUR_REQUEST_TEXT)
    try:
        await _call(message.chat.id).resume_stream(message.chat.id)
        q.set_state(message.chat.id, "playing")
        progress.resume(message.chat.id)
        await message.reply_text(f"▶️ {smallcaps_title('resumed')}.")
    except Exception as e:
        await message.reply_text(f"❌ {e}")


def _stopped_text(user) -> str:
    """⏹️ ᴘʟᴧʏʙᴧᴄᴋ sᴛσᴘᴘєᴅ ᴧηᴅ ᴄʟєᴧʀєᴅ ʙʏ <user> (user ka naam blue link)."""
    if user is not None:
        who = f'<a href="tg://user?id={user.id}">{esc(user.first_name or str(user.id))}</a>'
    else:
        who = esc("Admin")
    return f"⏹️ ᴘʟᴧʏʙᴧᴄᴋ sᴛσᴘᴘєᴅ ᴧηᴅ ᴄʟєᴧʀєᴅ ʙʏ {who}."


@bot.on_message(filters.command(["stop", "end"]) & filters.group)
async def stop_command(client, message: Message):
    if not await _can_control(client, message.chat.id, message.from_user.id):
        return await message.reply_text(NOT_YOUR_REQUEST_TEXT)
    try:
        await _call(message.chat.id).leave_group_call(message.chat.id)
    except Exception:
        pass
    q.clear(message.chat.id)
    progress.clear(message.chat.id)
    pool.release(message.chat.id)
    await message.reply_text(_stopped_text(message.from_user), parse_mode=ParseMode.HTML)


@bot.on_message(filters.command("autoplayon") & filters.group)
async def autoplayon_command(client, message: Message):
    if not await _is_group_admin(client, message.chat.id, message.from_user.id):
        return await message.reply_text(ADMIN_ONLY_TEXT)
    if not autoplay_allowed():
        return await message.reply_text(f"🔴 {smallcaps_title('autoplay is currently disabled by the owner')}.")
    q.set_autoplay(message.chat.id, True)
    await message.reply_text(f"✅ {smallcaps_title('autoplay turned on')} — {smallcaps_title('a related song will play after each track')}.")


@bot.on_message(filters.command("autoplayoff") & filters.group)
async def autoplayoff_command(client, message: Message):
    if not await _is_group_admin(client, message.chat.id, message.from_user.id):
        return await message.reply_text(ADMIN_ONLY_TEXT)
    q.set_autoplay(message.chat.id, False)
    await message.reply_text(f"🔴 {smallcaps_title('autoplay turned off')}.")


# ---------------------------------------------------------------------------
# /reload — sirf group admin/owner. Check karta hai bot khud admin hai ya nahi.
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("reload") & filters.group)
async def reload_command(client, message: Message):
    if not await _is_group_admin(client, message.chat.id, message.from_user.id):
        return await message.reply_text(ADMIN_ONLY_TEXT)

    me = await bot.get_me()
    try:
        bot_member = await client.get_chat_member(message.chat.id, me.id)
        is_bot_admin = bot_member.status in ADMIN_STATUSES
    except Exception as e:
        LOGGER.warning(f"Reload admin-check fail: {e}")
        is_bot_admin = False

    if is_bot_admin:
        await message.reply_text(f"✅ {smallcaps_title('reloaded successfully')}.")
    else:
        await message.reply_text(
            f"❌ {smallcaps_title('make me a group admin first, then run')} `/reload` {smallcaps_title('again')}."
        )


async def _play_next_or_autoplay(chat_id: int, edit_message: Message = None, reply_message: Message = None, silent_empty: bool = False, force_related: bool = False):
    """Queue mein agla track ho to wahi play karta hai. Nahi ho aur autoplay ON
    hai to khud ek related track dhoond kar play karta hai. Dono hi na milein
    to VC chhod deta hai. Skip button, /skip command, aur track khatam hone
    (on_stream_end) — teeno yahi function use karte hain."""
    q.set_loop(chat_id, 0)  # skip/next par loop band
    next_track = None if force_related else q.pop_next(chat_id)

    # Autoplay: queue khatam ho jaaye to YouTube ke Mix / related list se agla gaana
    # (KartikMusic jaisa). fplay ke local video par autoplay nahi chalta (uska YouTube id nahi hota).
    if not next_track and autoplay_allowed() and (force_related or q.get_autoplay(chat_id)):
        current = q.get_now_playing(chat_id)
        if current and current.get("local"):
            current = None
        seed_title = (current or {}).get("title", "").split("|")[0].strip() if current else None
        seed_id = (current or {}).get("id") if current else None
        if seed_title or seed_id:
            try:
                related = await search_related_track(
                    seed_title, exclude_ids=q.recently_played(chat_id), seed_id=seed_id
                )
            except Exception as e:
                LOGGER.warning(f"Autoplay search fail: {e}")
                related = None
            if related:
                try:
                    _want_video = bool((current or {}).get("video"))
                    related["stream_url"] = await (get_video_path if _want_video else get_stream_url)(related["id"])
                    related["video"] = _want_video
                    related["requested_by"] = smallcaps_title("autoplay")
                    related["requested_by_id"] = None
                    next_track = related
                except Exception as e:
                    LOGGER.warning(f"Autoplay stream fetch fail: {e}")

    if not next_track and force_related:
        if reply_message is not None:
            await reply_message.reply_text(f"❌ {smallcaps_title('could not find a related track right now')}.")
        return

    if not next_track:
        q.set_now_playing(chat_id, None)
        progress.clear(chat_id)
        try:
            await _call(chat_id).leave_group_call(chat_id)
        except Exception:
            pass
        pool.release(chat_id)
        if not silent_empty:
            text = f"⏭ {smallcaps_title('queue is empty, left the voice chat')}."
            if edit_message is not None:
                try:
                    await edit_message.edit_reply_markup(None)
                except Exception:
                    pass
                await edit_message.reply_text(text)
            elif reply_message is not None:
                await reply_message.reply_text(text)
        return

    try:
        await _call(chat_id).change_stream(chat_id, await _piped(chat_id, next_track))
    except Exception as e:
        if _is_peer_error(e):
            await _refresh_assistant_peers(chat_id)
        try:
            await _call(chat_id).join_group_call(chat_id, await _piped(chat_id, next_track))
        except Exception as e2:
            LOGGER.error(f"Play-next error: {e2!r}", exc_info=True)
            if reply_message is not None:
                await reply_message.reply_text(f"❌ {smallcaps_title('could not continue playback, try again')}.")
            return

    q.set_now_playing(chat_id, next_track)
    q.remember_played(chat_id, next_track.get("id"))
    await _send_now_playing(chat_id, next_track, edit_message=edit_message)


# ---------------------------------------------------------------------------
# Inline buttons (Now Playing card ke neeche)
# ---------------------------------------------------------------------------
@bot.on_callback_query(filters.regex("^m_"))
async def controls_callback(client, cq: CallbackQuery):
    chat_id = cq.message.chat.id
    action = cq.data

    # Playback-changing actions — sirf requester, group admin ya owner.
    # m_progress (sirf display) ko koi bhi dabaa sakta hai; close sahit baaki sab sirf
    # requester / group admin / owner.
    if action in ("m_resume", "m_pause", "m_skip", "m_stop", "m_seek_back", "m_seek_fwd",
                  "m_autoplay_toggle", "m_close"):
        if not await _can_control(client, chat_id, cq.from_user.id):
            return await cq.answer(NOT_YOUR_REQUEST_TEXT, show_alert=True)

    try:
        if action == "m_progress":
            await cq.answer()

        elif action == "m_resume":
            await _call(chat_id).resume_stream(chat_id)
            q.set_state(chat_id, "playing")
            progress.resume(chat_id)
            await cq.answer("▶️ Resumed")

        elif action == "m_pause":
            await _call(chat_id).pause_stream(chat_id)
            q.set_state(chat_id, "paused")
            progress.pause(chat_id)
            await cq.answer("⏸ Paused")

        elif action == "m_replay":
            track = q.get_now_playing(chat_id)
            if track:
                await _call(chat_id).change_stream(chat_id, await _piped(chat_id, track))
                progress.replay(chat_id)
                await cq.answer("🔁 Replaying")
            else:
                await cq.answer(smallcaps_title("nothing is playing right now"), show_alert=True)

        elif action in ("m_seek_back", "m_seek_fwd"):
            track = q.get_now_playing(chat_id)
            if not track:
                return await cq.answer(smallcaps_title("nothing is playing right now"), show_alert=True)
            total_sec = duration_to_seconds(track.get("duration"))
            current = progress.elapsed(chat_id)
            delta = -15 if action == "m_seek_back" else 15
            new_pos = max(0, min(current + delta, max(total_sec - 1, 0)) if total_sec else current + delta)
            try:
                await _call(chat_id).change_stream(
                    chat_id,
                    await _piped(chat_id, track, new_pos),
                )
                progress.seek_to(chat_id, new_pos)
                await cq.answer("⏪ -15s" if action == "m_seek_back" else "⏩ +15s")
            except Exception as e:
                LOGGER.warning(f"Seek fail: {e}")
                await cq.answer(f"❌ {smallcaps_title('could not seek')}.", show_alert=True)

        elif action == "m_skip":
            await cq.answer("⏭ Skipping")
            await _play_next_or_autoplay(chat_id, edit_message=cq.message)

        elif action == "m_stop":
            await _call(chat_id).leave_group_call(chat_id)
            q.clear(chat_id)
            progress.clear(chat_id)
            pool.release(chat_id)
            await cq.answer("⏹ Stopped")
            try:
                await cq.message.edit_reply_markup(None)
            except Exception:
                pass
            await cq.message.reply_text(_stopped_text(cq.from_user), parse_mode=ParseMode.HTML)

        elif action == "m_autoplay_toggle":
            new_value = not q.get_autoplay(chat_id)
            q.set_autoplay(chat_id, new_value)
            await cq.answer(
                f"🔁 {smallcaps_title('autoplay')} {smallcaps_title('on') if new_value else smallcaps_title('off')}"
            )
            track = q.get_now_playing(chat_id)
            if track:
                total_sec = duration_to_seconds(track.get("duration"))
                el = progress.elapsed(chat_id)
                await _edit_body(cq.message, _now_playing_caption(track), _controls_keyboard(chat_id, el, total_sec))

        elif action == "m_close":
            progress.cancel_task(chat_id)
            await cq.answer()
            try:
                await cq.message.delete()
            except Exception:
                pass

    except Exception as e:
        LOGGER.warning(f"Callback error ({action}): {e}")
        await cq.answer(f"❌ {e}", show_alert=True)



# ---------------------------------------------------------------------------
# /fplay — apna video (DM me bhejo ya kahi se bhi forward karo) group ke VC me
# assistant ke screen share se chalta hai.
#   1. group me /fplay -> bot niche ek button deta hai ("send video in dm")
#   2. button bot ka DM kholta hai (deep link) -> bot bolta hai video bhejo/forward karo
#   3. user video bhejta hai -> bot download karke usi group ke VC me play karta hai
# ---------------------------------------------------------------------------
FPLAY_DIR = os.path.abspath(os.path.join("downloads", "fplay"))
os.makedirs(FPLAY_DIR, exist_ok=True)
FPLAY_WAIT_SEC = 600  # button dabane ke baad itne seconds ke andar video bhejna hai

# user_id -> {"chat_id": int, "title": str, "expires": float}
_pending_fplay: dict = {}


def _fplay_cleanup(max_age_sec: int = 6 * 3600):
    """Purani downloaded fplay files hata deta hai (disk bharne se bachne ke liye)."""
    now = time.time()
    try:
        for name in os.listdir(FPLAY_DIR):
            path = os.path.join(FPLAY_DIR, name)
            if os.path.isfile(path) and now - os.path.getmtime(path) > max_age_sec:
                try:
                    os.remove(path)
                except OSError:
                    pass
    except OSError:
        pass


def _fplay_encode(chat_id: int) -> str:
    return str(chat_id).replace("-", "m")  # deep link payload mein "-" ki jagah "m"


def _fplay_decode(code: str) -> int:
    return int("-" + code[1:]) if code.startswith("m") else int(code)


def _fplay_media(m: Message):
    if m.video:
        return m.video
    if m.animation:
        return m.animation
    if m.video_note:
        return m.video_note
    doc = m.document
    if doc and (doc.mime_type or "").startswith("video/"):
        return doc
    return None


def _forward_source(m: Message) -> str:
    """Forward kiye gaye video ka source (\"forwarded from\" wala naam), warna khali."""
    try:
        c = getattr(m, "forward_from_chat", None)
        if c and getattr(c, "title", None):
            return c.title
        u = getattr(m, "forward_from", None)
        if u and getattr(u, "first_name", None):
            return u.first_name
        n = getattr(m, "forward_sender_name", None)
        if n:
            return n
        fo = getattr(m, "forward_origin", None)
        if fo:
            c = getattr(fo, "chat", None) or getattr(fo, "sender_chat", None)
            if c and getattr(c, "title", None):
                return c.title
            u = getattr(fo, "sender_user", None)
            if u and getattr(u, "first_name", None):
                return u.first_name
            n = getattr(fo, "sender_user_name", None)
            if n:
                return n
    except Exception:
        pass
    return ""


async def _probe_duration(path: str) -> int:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        return int(float(out.decode().strip() or 0))
    except Exception:
        return 0


def _fplay_ask_text(title: str) -> str:
    return (
        blockquote(f"❖ {smallcaps_title('fplay')} ✦") + "\n\n"
        + blockquote(
            f"🎬 {smallcaps_title('now send me a video here')}\n"
            f"» {smallcaps_title('you can forward it from anywhere')}\n"
            f"» {smallcaps_title('it will play in the vc of')} <b>{esc(title)}</b>\n"
            f"» {smallcaps_title('send within 10 minutes')}"
        )
    )


async def _fplay_prompt(message: Message, channel: bool):
    chat_id = message.chat.id
    uid = message.from_user.id if message.from_user else None

    # User ka command msg turant delete (baaki saare play commands jaisa)
    try:
        await message.delete()
    except Exception as e:
        LOGGER.warning(f"/fplay msg delete fail: {e}")

    if not fplay_enabled():
        return await bot.send_message(chat_id, f"🔴 {smallcaps_title('fplay is currently disabled by the owner')}.")

    if channel and not store.get_setting(chat_id, "channel"):
        return await bot.send_message(
            chat_id,
            f"❌ {smallcaps_title('no channel linked')}.\n{smallcaps_title('use')} `/channelplay [channel id]` {smallcaps_title('first')}.",
        )

    if (store.get_setting(chat_id, "playmode", "everyone") == "admins"
            and uid and not await _is_group_admin(bot, chat_id, uid)):
        return await bot.send_message(chat_id, f"🔒 {smallcaps_title('only admins can use play in this chat right now')}.")

    where = "linked channel" if channel else "voice chat"
    header = blockquote(f"❖ {smallcaps_title('cfplay' if channel else 'fplay')} ✦")
    body = blockquote(
        f"🎬 {smallcaps_title('send me any video in my dm')}\n"
        f"» {smallcaps_title('it will play in the ' + where)}\n"
        f"» {smallcaps_title('forwarded videos from anywhere work too')}"
    )
    # Callback button: click par bot khud user ko DM me "video bhejo" msg bhejta hai.
    # DM band/bot start nahi kiya ho to deep link se DM khulta hai (/start fv_<chat>).
    markup = InlineKeyboardMarkup([[
        _btn(smallcaps_title('send video in dm'),
             callback_data="cfplay_go" if channel else "fplay_go", style="success")
    ]])
    await bot.send_message(chat_id, f"{header}\n\n{body}", reply_markup=markup, disable_web_page_preview=True)


@bot.on_message(filters.command("fplay") & filters.group)
async def fplay_command(client, message: Message):
    await _fplay_prompt(message, channel=False)


@bot.on_message(filters.command("cfplay") & filters.group)
async def cfplay_command(client, message: Message):
    """Linked channel (/channelplay) ke VC me apna video chalane ke liye."""
    await _fplay_prompt(message, channel=True)


async def _channel_title(ch_id: int) -> str:
    try:
        return (await bot.get_chat(ch_id)).title or "channel"
    except Exception:
        return "channel"


async def _fplay_go(cq: CallbackQuery, channel: bool):
    """Group wala button dabaya -> user ke DM me bot khud video maangta hai."""
    group_id = cq.message.chat.id
    uid = cq.from_user.id

    if not fplay_enabled():
        return await cq.answer(smallcaps_title("fplay is currently disabled by the owner"), show_alert=True)

    if (store.get_setting(group_id, "playmode", "everyone") == "admins"
            and not await _is_group_admin(bot, group_id, uid)):
        return await cq.answer(smallcaps_title("only admins can use play in this chat right now"), show_alert=True)

    play_chat, title = group_id, cq.message.chat.title or "group"
    if channel:
        play_chat = store.get_setting(group_id, "channel")
        if not play_chat:
            return await cq.answer(smallcaps_title("no channel linked, use /channelplay first"), show_alert=True)
        title = await _channel_title(play_chat)

    _pending_fplay[uid] = {
        "chat_id": play_chat, "title": title, "channel": channel,
        "expires": time.time() + FPLAY_WAIT_SEC, "asked_at": time.time(),
    }
    me = await bot.get_me()
    dm_url = f"https://t.me/{me.username}?start=fv_{'c' if channel else ''}{_fplay_encode(group_id)}"
    try:
        await bot.send_message(uid, _fplay_ask_text(title), disable_web_page_preview=True)
        await db.add_user(uid)
    except Exception:
        # Bot ne user ko pehle DM nahi kiya -> deep link se DM khulega, Start dabate hi video maangega
        _pending_fplay[uid].pop("asked_at", None)
    try:
        # DM khol do. DM bhej chuke ho to _fplay_deeplink 20s tak duplicate msg rokta hai.
        await cq.answer(url=dm_url)
    except Exception:
        await cq.answer(smallcaps_title("open my dm, press start, then send /fv"), show_alert=True)


@bot.on_callback_query(filters.regex("^fplay_go$"))
async def fplay_go_cb(client, cq: CallbackQuery):
    await _fplay_go(cq, channel=False)


@bot.on_callback_query(filters.regex("^cfplay_go$"))
async def cfplay_go_cb(client, cq: CallbackQuery):
    await _fplay_go(cq, channel=True)


async def _fplay_deeplink(message: Message, code: str):
    """DM me /start fv_<chat> (ya purana fplay_<chat>; channel ke liye fv_c<group>) aaya — ab video maango."""
    uid = message.from_user.id
    await db.add_user(uid)

    if not fplay_enabled():
        return await message.reply_text(f"🔴 {smallcaps_title('fplay is currently disabled by the owner')}.")

    pend = _pending_fplay.get(uid)
    channel = False
    if code:
        try:
            channel = code.startswith("c")
            group_id = _fplay_decode(code[1:] if channel else code)
        except ValueError:
            return await message.reply_text(f"❌ {smallcaps_title('this link is not valid, use')} `/fplay` {smallcaps_title('in the group again')}.")
        play_chat = group_id
        if channel:
            play_chat = store.get_setting(group_id, "channel")
            if not play_chat:
                return await message.reply_text(
                    f"❌ {smallcaps_title('no channel linked, use')} `/channelplay` {smallcaps_title('in the group first')}."
                )
    elif pend and time.time() <= pend["expires"]:
        group_id = play_chat = pend["chat_id"]
        channel = bool(pend.get("channel"))
        if channel:
            group_id = None   # pehle hi button par check ho chuka hai
    else:
        return await message.reply_text(
            f"❌ {smallcaps_title('first use')} `/fplay` {smallcaps_title('in the group and press the button')}."
        )

    # Button click par bot ne abhi DM bhej diya hai -> duplicate msg nahi
    if pend and pend["chat_id"] == play_chat and time.time() - pend.get("asked_at", 0) < 20:
        return

    try:
        if group_id is not None:
            member = await bot.get_chat_member(group_id, uid)
            if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                raise ValueError("not a member")
        title = (await _channel_title(play_chat)) if channel else ((await bot.get_chat(play_chat)).title or "group")
    except Exception:
        return await message.reply_text(
            f"❌ {smallcaps_title('you are not in that group, or i am not there')}.\n"
            f"{smallcaps_title('use')} `/fplay` {smallcaps_title('inside the group')}."
        )

    _pending_fplay[uid] = {"chat_id": play_chat, "title": title, "channel": channel,
                           "expires": time.time() + FPLAY_WAIT_SEC, "asked_at": time.time()}
    await message.reply_text(_fplay_ask_text(title), disable_web_page_preview=True)


@bot.on_message(filters.command("fv") & filters.private)
async def fv_command(client, message: Message):
    """DM me /fv — group se button dabane ke baad bot dobara video maange (fallback)."""
    await _fplay_deeplink(message, "")


def _fplay_receive_filter(_, __, m: Message) -> bool:
    if not m.from_user:
        return False
    uid = m.from_user.id
    if uid in _pending_addvd or uid in _pending_addvd2:  # owner ka /addvd wala flow alag hai
        return False
    return uid in _pending_fplay


def _fplay_dl_text(pct: int, done: bool = False) -> str:
    head = f"⏳ {smallcaps_title('downloading your video, please wait')}..."
    if done:
        head = f"✅ {smallcaps_title('download complete, starting playback')}..."
    return f"{head}\n\n📥 {pct}/100"


async def _fplay_dl_progress(current: int, total: int, status: Message, state: dict):
    """Download ke dauran DM wale status msg me 35/100 jaisa progress (throttled, FloodWait se bachne ko)."""
    if not total:
        return
    pct = min(100, int(current * 100 / total))
    now = time.monotonic()
    if pct == state["pct"] or (pct < 100 and now - state["t"] < 2.0):
        return
    state["pct"], state["t"] = pct, now
    try:
        await status.edit_text(_fplay_dl_text(pct))
    except Exception:
        pass


@bot.on_message(
    filters.private
    & (filters.video | filters.animation | filters.video_note | filters.document)
    & filters.create(_fplay_receive_filter)
)
async def fplay_receive(client, message: Message):
    uid = message.from_user.id
    pend = _pending_fplay.get(uid)
    if not pend or time.time() > pend["expires"]:
        _pending_fplay.pop(uid, None)
        return await message.reply_text(
            f"⌛ {smallcaps_title('time is up')}. {smallcaps_title('use')} `/fplay` {smallcaps_title('in the group again')}."
        )

    media = _fplay_media(message)
    if media is None:
        return await message.reply_text(f"❌ {smallcaps_title('that is not a video, send a video file')}.")

    size = getattr(media, "file_size", 0) or 0
    if size > config.FPLAY_MAX_MB * 1024 * 1024:
        return await message.reply_text(
            f"❌ {smallcaps_title('video is too big')}. {smallcaps_title('max size')}: {config.FPLAY_MAX_MB} MB."
        )

    if not fplay_enabled():
        _pending_fplay.pop(uid, None)
        return await message.reply_text(f"🔴 {smallcaps_title('fplay is currently disabled by the owner')}.")

    chat_id = pend["chat_id"]
    if chat_id in store.blchats:
        _pending_fplay.pop(uid, None)
        return await message.reply_text(f"❌ {smallcaps_title('this group is blacklisted')}.")

    _pending_fplay.pop(uid, None)
    status = await message.reply_text(_fplay_dl_text(0))
    _fplay_cleanup()

    ext = os.path.splitext(getattr(media, "file_name", None) or "")[1] or ".mp4"
    path = os.path.join(FPLAY_DIR, f"{uid}_{message.id}_{int(time.time())}{ext}")
    try:
        dl_state = {"pct": -1, "t": 0.0}
        got = await message.download(
            file_name=path, progress=_fplay_dl_progress, progress_args=(status, dl_state),
        )
    except Exception as e:
        LOGGER.error(f"fplay download fail: {e!r}")
        got = None
    if not got or not os.path.isfile(got):
        return await status.edit_text(f"❌ {smallcaps_title('could not download this video, try again')}.")
    # 100/100 hote hi play shuru
    try:
        await status.edit_text(_fplay_dl_text(100, done=True))
    except Exception:
        pass

    thumb_path = None
    try:
        thumbs = getattr(media, "thumbs", None)
        if thumbs:
            thumb_path = await bot.download_media(thumbs[0].file_id, file_name=path + ".jpg")
    except Exception:
        thumb_path = None

    duration = int(getattr(media, "duration", 0) or 0) or await _probe_duration(got)

    name = getattr(media, "file_name", None)
    raw = ((message.caption or "").strip().split("\n")[0]
           or (os.path.splitext(name)[0] if name else "")
           or "Telegram Video")
    raw = raw.replace("|", "-")[:60]
    src = _forward_source(message)
    title = raw + (f" | Forwarded from {src.replace('|', '-')[:40]}" if src else "")

    track = {
        "id": f"fplay_{getattr(media, 'file_unique_id', message.id)}",
        "title": title,
        "duration": format_duration(duration),
        "thumbnail": thumb_path,
        "stream_url": got,
        "video": True,
        "local": True,
        "requested_by": message.from_user.first_name or "Someone",
        "requested_by_id": uid,
    }
    await _fplay_enqueue(chat_id, track, status, uid, pend)


async def _fplay_enqueue(chat_id: int, track: dict, status: Message, uid: int, pend: dict):
    asst = pool.pick_for_chat(chat_id)
    joined, reason = await ensure_assistant_in_chat(chat_id, asst.client)
    if not joined:
        if not q.is_playing(chat_id):
            pool.release(chat_id)
        if reason == "flood_wait":
            return await status.edit_text(ASSISTANT_FLOOD_TEXT)
        return await status.edit_text(_assistant_not_joined_text(asst.username))

    # Pehle se kuch baj raha hai -> queue me daalo
    if q.is_playing(chat_id):
        position = q.push(chat_id, track)
        main = smallcaps_title(esc(track["title"].split("|")[0].strip()))
        requester_tag = f"[{smallcaps_title(track['requested_by'])}](tg://user?id={uid})"
        header = blockquote(f"❖ {smallcaps_title('queued to play')}..!! ✦")
        body = expandable_blockquote(f"» 『 #{position} • {main} 』")
        meta = expandable_blockquote(
            f"⌾ {smallcaps_title('duration')} : {esc(track['duration'])}\n"
            f"⌾ {smallcaps_title('requested by')} : {requester_tag}"
        )
        await bot.send_message(chat_id, f"{header}\n\n{body}\n\n{meta}", disable_web_page_preview=True)
        return await status.edit_text(f"✅ {smallcaps_title('added to the queue')} #{position}.")

    await _start_playing(chat_id, track)

    if q.get_now_playing(chat_id) is track:
        where = "linked channel vc" if pend.get("channel") else "group vc"
        await status.edit_text(f"✅ {smallcaps_title('your video is playing in the ' + where)} 🎬")
    else:
        # VC shuru nahi ho paya -> user ko dobara video bhejne ka mauka do (file dobara download hogi)
        pool.release(chat_id)
        _pending_fplay[uid] = {"chat_id": chat_id, "title": pend.get("title", "group"),
                               "channel": pend.get("channel", False),
                               "expires": time.time() + FPLAY_WAIT_SEC}
        await status.edit_text(
            f"❌ {smallcaps_title('could not start it in the vc')}.\n"
            f"{smallcaps_title('start the voice chat in the group, then send the video here again')}."
        )


# ---------------------------------------------------------------------------
# Owner: /addvd /delvd — /start message ke saath jaane wala image/video/gif
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("addvd") & OWNER_FILTER)
async def addvd_command(client, message: Message):
    _pending_addvd.add(message.from_user.id)
    await message.reply_text(
        f"🖼 {smallcaps_title('ab ek image, video ya gif bhejo — wahi ab se PRIVATE start message ke saath sabko jayega')}."
    )


@bot.on_message(filters.command("delvd") & OWNER_FILTER)
async def delvd_command(client, message: Message):
    await db.delete_start_media()
    _pending_addvd.discard(message.from_user.id)
    await message.reply_text(f"🗑 {smallcaps_title('private start message media hata diya gaya')}.")


@bot.on_message(filters.command("addvd2") & OWNER_FILTER)
async def addvd2_command(client, message: Message):
    _pending_addvd2.add(message.from_user.id)
    await message.reply_text(
        f"🖼 {smallcaps_title('ab ek image, video ya gif bhejo — wahi ab se GROUP start message ke saath sabko jayega')}."
    )


@bot.on_message(filters.command("delvd2") & OWNER_FILTER)
async def delvd2_command(client, message: Message):
    await db.delete_group_start_media()
    _pending_addvd2.discard(message.from_user.id)
    await message.reply_text(f"🗑 {smallcaps_title('group start message media hata diya gaya')}.")


@bot.on_message(
    (filters.photo | filters.video | filters.animation)
    & OWNER_FILTER
    & filters.create(
        lambda _, __, m: bool(m.from_user)
        and (m.from_user.id in _pending_addvd or m.from_user.id in _pending_addvd2)
    )
)
async def addvd_receive(client, message: Message):
    is_group_variant = message.from_user.id in _pending_addvd2
    _pending_addvd.discard(message.from_user.id)
    _pending_addvd2.discard(message.from_user.id)

    if message.photo:
        file_id, media_type = message.photo.file_id, "photo"
    elif message.video:
        file_id, media_type = message.video.file_id, "video"
    elif message.animation:
        file_id, media_type = message.animation.file_id, "animation"
    else:
        return

    if is_group_variant:
        await db.set_group_start_media(file_id, media_type)
        await message.reply_text(f"✅ {smallcaps_title('group start message media set ho gaya')}.")
    else:
        await db.set_start_media(file_id, media_type)
        await message.reply_text(f"✅ {smallcaps_title('private start message media set ho gaya')}.")


# ---------------------------------------------------------------------------
# /id — user aur chat id batao
# ---------------------------------------------------------------------------
@bot.on_message(filters.command("id"))
async def id_command(client, message: Message):
    user_id = message.from_user.id if message.from_user else "Unknown"
    lines = [f"👤 **{smallcaps_title('your id')}:** `{user_id}`"]
    if message.chat.type != "private":
        lines.append(f"👥 **{smallcaps_title('chat id')}:** `{message.chat.id}`")
    if message.reply_to_message and message.reply_to_message.from_user:
        lines.append(f"↩️ **{smallcaps_title('replied user id')}:** `{message.reply_to_message.from_user.id}`")
    await message.reply_text("\n".join(lines))
