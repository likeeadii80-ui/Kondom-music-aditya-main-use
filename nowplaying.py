"""
Video ke thumbnail ke upar ek chhota music-player jaisa overlay banata hai
(title + progress bar) — screenshot mein dikhne wale "now playing" card jaisa.
Yeh sirf ek static image hai; asli controls neeche wale inline buttons hain.
"""

import io
import re
import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageFilter

from clients import LOGGER

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _load_font(size: int):
    for path in FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


async def _download_image(url: str) -> "Image.Image | None":
    if not url:
        return None
    # /fplay ke video ka thumbnail local file hota hai (URL nahi)
    if not str(url).startswith(("http://", "https://")):
        try:
            return Image.open(url).convert("RGB")
        except Exception as e:
            LOGGER.warning(f"Local thumbnail open fail: {e}")
            return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as e:
        LOGGER.warning(f"Thumbnail download fail: {e}")
        return None


async def generate_now_playing_card(thumbnail_url: str, title: str = "", duration_str: str = "") -> "io.BytesIO | None":
    """Now Playing ke liye POORA thumbnail (crop nahi, neeche koi naam/text nahi).
    YouTube ho to maxres (16:9, bina kaali patti) pehle try hota hai, na mile to diya hua thumbnail.
    BytesIO JPEG deta hai, ya None (fallback: seedha URL)."""
    candidates = []
    url = str(thumbnail_url or "")
    m = re.search(r"i\.ytimg\.com/vi/([0-9A-Za-z_-]{11})/", url)
    if m:
        candidates.append(f"https://i.ytimg.com/vi/{m.group(1)}/maxresdefault.jpg")
    if url:
        candidates.append(url)

    base = None
    for cand in candidates:
        img = await _download_image(cand)
        if img is None:
            continue
        if base is None:
            base = img
        if img.size[0] >= 320:
            base = img
            break
    if base is None:
        return None
    try:
        if base.size[0] > 1280:
            h = int(base.size[1] * 1280 / base.size[0])
            base = base.resize((1280, h))
        buf = io.BytesIO()
        buf.name = "now_playing.jpg"
        base.save(buf, format="JPEG", quality=92)
        buf.seek(0)
        return buf
    except Exception as e:
        LOGGER.warning(f"Now playing thumbnail prepare fail: {e}")
        return None
