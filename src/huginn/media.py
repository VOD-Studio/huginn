"""Shared Telegram image extraction, download, validation and encoding."""

from __future__ import annotations

import base64
import io

from PIL import Image, ImageOps
from telegram import Bot, Document, Message, PhotoSize

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
CHAT_IMAGE_MAX_SIDE = 2048
SUMMARY_IMAGE_MAX_SIDE = 1280
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")


def image_attachment(msg: Message) -> PhotoSize | Document | None:
    if msg.photo:
        return msg.photo[-1]
    if msg.document and not getattr(msg, "animation", None) and (msg.document.mime_type or "").startswith("image/"):
        return msg.document
    return None


async def download_image(bot: Bot, file_id: str, *, file_size: int | None = None) -> bytes:
    if file_size and file_size > MAX_IMAGE_BYTES:
        raise ValueError("请发 10 MB 以内的图片。")
    file = await bot.get_file(file_id)
    if not file.file_path:
        raise ValueError("无法下载这张图片，请重新发送。")
    if file.file_size and file.file_size > MAX_IMAGE_BYTES:
        raise ValueError("请发 10 MB 以内的图片。")
    raw = await file.download_as_bytearray()
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("请发 10 MB 以内的图片。")
    return bytes(raw)


def encode_image_data_url(raw: bytes | bytearray, *, max_side: int = CHAT_IMAGE_MAX_SIDE) -> str:
    return f"data:image/jpeg;base64,{encode_jpeg_base64(raw, max_side=max_side)}"


def encode_jpeg_base64(raw: bytes | bytearray, *, max_side: int = CHAT_IMAGE_MAX_SIDE) -> str:
    """Validate, orient, resize and re-encode as a metadata-free JPEG."""
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("请发 10 MB 以内的图片。")
    try:
        with Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
                raise ValueError("请发 1600 万像素以内的静态图片。")
            transposed = ImageOps.exif_transpose(image)
            if max(transposed.size) > max_side:
                transposed.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            rgba = transposed.convert("RGBA")
            rgb = Image.new("RGB", transposed.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            rgb.save(output, "JPEG", quality=88, optimize=True)
            return base64.b64encode(output.getvalue()).decode("ascii")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("请发有效的 JPG、PNG 或 WebP 静态图片。") from exc
