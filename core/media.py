"""Normalize and describe incoming visual media."""

import asyncio
import base64
import mimetypes
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

import httpx

from .db import parse_tags
from .sticker_guard import category_label, normalize_category, screen_text_for_sticker

GENERIC = {"", "generic", "unknown", "untagged", "default", "neutral", "sticker", "emoji"}


def file_to_data_uri(path: str | Path, max_bytes: int = 2_000_000) -> str | None:
    path = Path(path)
    mime, _ = mimetypes.guess_type(path.name)
    if max_bytes <= 0 or not mime or not mime.startswith("image/"):
        return None
    try:
        if not path.is_file():
            return None
        with path.open("rb") as file:
            content = file.read(max_bytes + 1)
    except (OSError, ValueError):
        return None
    if not content or len(content) > max_bytes:
        return None
    return f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"


def extract_video_keyframe(video_path_or_url: str, cover_url: str = "") -> str | None:
    if cover_url:
        return cover_url
    if not video_path_or_url or "://" in video_path_or_url:
        return None
    try:
        path = Path(video_path_or_url)
        if not path.is_file() or not (ffmpeg := shutil.which("ffmpeg")):
            return None
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
             "-i", str(path.resolve()), "-map", "0:v:0", "-frames:v", "1",
             "-vf", "scale=640:640:force_original_aspect_ratio=decrease",
             "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=8,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.stdout:
        return f"data:image/jpeg;base64,{base64.b64encode(result.stdout).decode('ascii')}"
    return None


def _image_source(value: str) -> str | None:
    if value.startswith(("https://", "http://", "data:image/")):
        return value
    return file_to_data_uri(value)


async def resolve_image_for_vision(value: str, max_bytes: int = 4_000_000) -> str | None:
    """Return a data URI whenever possible so external vision APIs can read local or QQ-hosted images."""
    if not isinstance(value, str) or not value.strip() or value.strip() in {"[sticker]", "[image]"}:
        return None
    value = value.strip()
    if value.startswith("data:image/"):
        return value
    if not value.startswith(("https://", "http://")):
        return await asyncio.to_thread(file_to_data_uri, value, max_bytes)
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.get(value)
            response.raise_for_status()
            content = response.content
            content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content and len(content) <= max_bytes and content_type.startswith("image/"):
                return f"data:{content_type};base64,{base64.b64encode(content).decode('ascii')}"
    except (httpx.HTTPError, OSError, ValueError):
        pass
    return value


async def describe_image_with_vision(llm, image_source: str, *, is_sticker: bool = False,
                                     owner_private: bool = False) -> str:
    resolved = await resolve_image_for_vision(image_source)
    if not resolved:
        return ""
    prompt = (
        "用一句简短自然的中文描述这张表情包/梗图的画面、角色动作、文字和表达的情绪（不超过60字）。只描述看得到的事实，不要加客服话术。"
        if is_sticker else
        "用1到2句简短自然的中文描述这张图片里看得到的核心画面、文字信息或场景（不超过120字）。只描述事实，不要加客服话术。"
    )
    try:
        text = await llm.chat(
            [{"role": "user", "content": prompt}],
            route="vision", images=[resolved], is_owner_private=owner_private,
            task_type="sticker_chat_vision" if is_sticker else "chat_vision",
            max_tokens=2048,
        )
    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
        return ""
    return " ".join(text.split())[:200] if isinstance(text, str) else ""


async def analyze_incoming_media(llm, sticker_images: list[str], videos: list[dict]) -> dict:
    sticker_notes, video_notes = [], []
    for sticker in sticker_images:
        if not (image := _image_source(sticker)):
            continue
        try:
            note = await llm.describe_sticker(image)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            continue
        if any(note.values()):
            sticker_notes.append(note)

    for video in videos:
        source = (video.get("video_path_or_url") or video.get("file_path") or video.get("path")
                  or video.get("url") or "")
        cover = video.get("cover_url") or ""
        frame = await asyncio.to_thread(extract_video_keyframe, source, cover)
        summary = ""
        if frame:
            try:
                summary = await llm.chat(
                    [{"role": "user", "content": "用一句简短中文描述视频帧里看得到的内容。"}],
                    route="vision", images=[frame], task_type="video_summary", max_tokens=800,
                )
            except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                pass
        if not summary.strip():
            try:
                path = unquote(urlsplit(source).path) if "://" in source else source
            except ValueError:
                path = ""
            name = video.get("filename") or Path(path).name
            summary = ": ".join(filter(None, (name, video.get("caption")))) or "Video"
        video_notes.append(summary)
    return {"sticker_notes": sticker_notes, "video_notes": video_notes}


GENERICS_HEX = re.compile(r"^[0-9a-f]{32,64}$", re.I)


def _is_generic_tag(tag: str) -> bool:
    cleaned = (tag or "").strip()
    return cleaned.casefold() in GENERIC or bool(GENERICS_HEX.fullmatch(cleaned))


async def auto_tag_stickers(db, llm, limit: int = 20, *, sticker_dir: Path | None = None) -> dict:
    counts = {"tagged": 0, "disabled": 0, "skipped": 0, "errors": 0}
    candidates = 0
    if sticker_dir is None:
        data_dir = getattr(getattr(llm, "config", None), "data_dir", None)
        if data_dir is not None and (Path(data_dir) / "stickers").is_dir():
            sticker_dir = (Path(data_dir) / "stickers").resolve()
        else:
            sticker_dir = (db.path.parent / "stickers").resolve()
    else:
        sticker_dir = Path(sticker_dir).resolve()
    for sticker in db.query("SELECT * FROM stickers WHERE enabled = 1 ORDER BY id DESC"):
        if candidates >= limit:
            break
        existing_cat = (sticker.get("category") or "").strip()
        tags_needed = all(_is_generic_tag(tag) for tag in parse_tags(sticker["tags"]))
        emotion_needed = (sticker["emotion"] or "").strip().casefold() in GENERIC
        cat_needed = not existing_cat or existing_cat == "general"
        if not (tags_needed or emotion_needed or cat_needed):
            counts["skipped"] += 1
            continue
        candidates += 1
        stored_path = sticker["file_path"] or ""
        image = _image_source(stored_path)
        if not image and stored_path:
            local_path = (sticker_dir / PureWindowsPath(stored_path).name).resolve()
            if local_path.is_relative_to(sticker_dir):
                image = file_to_data_uri(local_path)
        if not image:
            counts["skipped"] += 1
            continue
        try:
            note = await llm.describe_sticker(image)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            counts["errors"] += 1
            continue
        desc = str(note.get("description") or "").strip()
        ok_desc, _ = screen_text_for_sticker(desc)
        if not ok_desc or re.search(
            r"截图|聊天记录|身份证|学号|账单|订单|病历|通知|二维码|付款码|隐私|网页|文档|表格|代码截图", desc,
        ):
            db.update("stickers", sticker["id"], enabled=0)
            counts["disabled"] += 1
            continue
        updates = {}
        tags = [tag.strip() for tag in note.get("tags", []) if tag.strip().casefold() not in GENERIC]
        emotion = note.get("emotion", "").strip()
        inferred_cat = normalize_category(emotion or " ".join(tags) or desc)
        if cat_needed and inferred_cat:
            updates["category"] = inferred_cat
        label = category_label(inferred_cat)
        if inferred_cat != "general" and label not in tags:
            tags.insert(0, label)
        if tags_needed and tags:
            updates["tags"] = tags
        if emotion_needed and (emotion.casefold() not in GENERIC or inferred_cat != "general"):
            updates["emotion"] = emotion if emotion.casefold() not in GENERIC else label
        if not updates:
            counts["skipped"] += 1
            continue
        with db.transaction():
            current = db.get("stickers", sticker["id"])
            if current and current["enabled"] and all(
                current[key] == sticker[key] for key in ("file_path", "tags", "emotion")
            ):
                db.update("stickers", sticker["id"], **updates)
                counts["tagged"] += 1
            else:
                counts["skipped"] += 1
    return counts
