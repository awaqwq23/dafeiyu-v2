"""Screening and classification helpers for incoming and outbound stickers."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

MAX_STICKER_BYTES = 5 * 1024 * 1024

CATEGORY_LABELS: dict[str, str] = {
    "happy": "开心",
    "sad": "委屈",
    "angry": "生气",
    "confused": "疑惑",
    "comfort": "安慰",
    "playful": "玩梗",
    "greeting": "打招呼",
    "tired": "困倦",
    "food": "干饭",
    "affection": "亲昵",
    "general": "日常",
}

VALID_CATEGORIES = tuple(CATEGORY_LABELS.keys())

PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("id_card", re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("credential_or_contact", re.compile(
        r"(?:QQ|微信号?|wx|VX|电话|手机|号码|联系方式|收货地址|身份证|学号|密码|账号|订单号?|快递单号?|"
        r"银行卡|卡号|支付宝|验证码|课表|教室|寝室|宿舍|学院|班级|辅导员|班群|群号)\s*[:：]?\s*[A-Za-z0-9@._-]{2,}",
        re.I,
    )),
    ("money_or_ticket", re.compile(
        r"(?:支付成功|账单|实付款|银行卡|尾号|取件码|快递单号|身份证|护照|驾照|病历|处方|体检|发票|"
        r"车票|机票|登机牌|座位号|出发站|到达站|小红书号|抖音号)"
    )),
    ("chat_screenshot", re.compile(
        r"(?:撤回了一条消息|对方正在输入|昨天\s*\d{1,2}:\d{2}|今天\s*\d{1,2}:\d{2}|消息已发出|微信聊天|contributions in the last year)",
        re.I,
    )),
    ("personal_doc", re.compile(
        r"(?:成绩单|准考证|课程表|实验报告|毕业论文|毕业设计|通知书|教务|选课|192\.168\.|127\.0\.0\.1|C:\\Users|D:\\|sk-[A-Za-z0-9]{10,})"
    )),
    ("nsfw_text", re.compile(r"(?:龟頭|龟头|性交|做爱|约炮|裸照|色情片)")),
)

CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("comfort", re.compile(r"抱抱|摸头|安慰|辛苦|别难过|陪着|没事|不哭|加油|心疼|顺毛|稳住|会好的|摸摸|贴贴")),
    ("greeting", re.compile(r"早安|早上好|早呀|早啊|你好|在吗|哈喽|来了|来啦|晚安|拜拜|再见|欢迎")),
    ("tired", re.compile(r"困了|好困|睡了|睡觉|熬夜|好累|疲惫|不想动|摸鱼|发呆|打盹|早八|下班")),
    ("food", re.compile(r"干饭|吃饭|饿了|奶茶|火锅|外卖|好吃|宵夜|烧烤|咖啡|泡面|啃")),
    ("affection", re.compile(r"喜欢|爱你|爱了|么么|可爱|撒娇|卖萌|亲亲|害羞|乖|比心")),
    ("happy", re.compile(r"开心|哈哈|笑死|好耶|快乐|棒|赞|谢谢|感谢|庆祝|哇|爽|舒服|牛|强|太好了|欧耶|嘿嘿|嘻嘻|乐|666|绝了")),
    ("angry", re.compile(r"生气|气死|怒|滚|烦|骂|拳|打你|咬|踢|揍|刀|杀了|闭嘴|住口|恶心|有病|神经|逆天|绷不住|讨厌|滚蛋|破防|急了|不服|哼|拒绝|才不")),
    ("sad", re.compile(r"哭|难过|委屈|伤心|泪|呜呜|寄|完了|崩|绝望|惨|苦|孤单|社恐|自闭|躺平|摆烂|心碎|难受|emo|痛苦|麻了|可怜|倒霉")),
    ("confused", re.compile(r"问号|疑惑|什么|啥|啊\?|怎么|为啥|真的假的|真的吗|不懂|懵|晕|思考|想想|看戏|吃瓜|震惊|呆|愣|无语|汗|尴尬|滑稽|偷看|暗中观察|盯|嗯\?|\?\?|离谱|抽象")),
    ("playful", re.compile(r"串|梗|整活|嚣张|得意|略略|才怪|才没有|才不是|骗你的|坏笑|狗|猫|咸鱼|肥鱼|摆|游戏|赢|输|菜|典|孝|蚌|润")),
)

LABEL_TO_CATEGORY: dict[str, str] = {
    "开心": "happy", "大笑": "happy", "高兴": "happy", "搞笑": "happy", "得意": "playful",
    "委屈": "sad", "大哭": "sad", "悲伤": "sad", "伤心": "sad", "难过": "sad", "心碎": "sad", "可怜": "sad", "破防": "sad",
    "生气": "angry", "愤怒": "angry", "拒绝": "angry", "傲娇": "angry", "威胁": "angry", "不服": "angry", "等着": "angry",
    "疑惑": "confused", "震惊": "confused", "惊讶": "confused", "无语": "confused", "吃瓜": "confused", "暗中观察": "confused",
    "安慰": "comfort", "鼓励": "comfort", "抱抱": "comfort", "心疼": "comfort",
    "打招呼": "greeting", "问好": "greeting", "告别": "greeting",
    "困倦": "tired", "睡觉": "tired", "发呆": "tired", "疲惫": "tired",
    "干饭": "food", "满足": "food", "馋": "food",
    "撒娇": "affection", "卖萌": "affection", "亲昵": "affection", "可爱": "affection", "互动": "playful",
    "玩梗": "playful", "调侃": "playful", "反串": "playful", "搞怪": "playful",
    "日常": "general", "其他": "general", "中性": "general", "通用": "general",
}


def normalize_category(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return "general"
    low = val.casefold()
    if low in CATEGORY_LABELS:
        return low
    for key, label in CATEGORY_LABELS.items():
        if val == label:
            return key
    for label, key in LABEL_TO_CATEGORY.items():
        if label in val:
            return key
    return classify_sticker_text(val)


def classify_sticker_text(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return "general"
    for cat, pattern in CATEGORY_PATTERNS:
        if pattern.search(cleaned):
            return cat
    return "general"


def category_label(category: str | None) -> str:
    return CATEGORY_LABELS.get(normalize_category(category), "日常")


def screen_text_for_sticker(
    text: str,
    *,
    width: int = 0,
    height: int = 0,
    size_bytes: int = 0,
    ext: str = "",
) -> tuple[bool, list[str]]:
    """Return (allowed, rejection_reasons) for a candidate sticker image."""
    reasons: list[str] = []
    if size_bytes > MAX_STICKER_BYTES:
        reasons.append("file_too_large")
    cleaned = (text or "").strip()
    for label, pattern in PRIVACY_PATTERNS:
        if pattern.search(cleaned):
            reasons.append(f"privacy:{label}")
            break
    char_count = len(re.sub(r"\s+", "", cleaned))
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if height and width and (height / width) >= 1.9 and char_count >= 20:
        reasons.append("tall_text_screenshot")
    if char_count >= 45 or len(lines) >= 8:
        reasons.append("text_heavy")
    elif char_count >= 28 and len(lines) >= 5:
        reasons.append("possible_screenshot_text")
    elif ext.lower() in {".png", ".jpg", ".jpeg", ".webp"} and width >= 700 and height >= 700 and char_count >= 28:
        reasons.append("large_text_image")
    return (len(reasons) == 0), reasons


def infer_reply_categories(context_text: str, facet: str = "lazy_daily") -> tuple[str, ...]:
    """Return allowed sticker categories for a reply; empty tuple suppresses sticker sending."""
    if facet in {"genuine_comfort", "reliable_partner"}:
        return ()
    text = (context_text or "").strip()
    if not text:
        return ()
    cat = classify_sticker_text(text)
    if cat == "comfort":
        return ("comfort", "affection")
    if cat == "happy":
        return ("happy", "playful")
    if cat == "sad":
        return ("sad", "comfort")
    if cat == "angry":
        return ("angry", "playful")
    if cat == "confused":
        return ("confused", "playful")
    if cat == "greeting":
        return ("greeting", "happy", "affection")
    if cat == "tired":
        return ("tired", "comfort")
    if cat == "food":
        return ("food", "happy")
    if cat == "affection":
        return ("affection", "happy", "greeting")
    if cat == "playful":
        return ("playful", "happy", "confused")
    return ()


def inspect_image_bytes(raw: bytes) -> tuple[int, int, str]:
    """Return (width, height, ext) best-effort without requiring Pillow."""
    ext = ""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        ext = ".jpg"
    elif raw.startswith((b"GIF87a", b"GIF89a")):
        ext = ".gif"
    elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        ext = ".webp"
    elif raw.startswith(b"BM"):
        ext = ".bmp"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as img:
            return img.size[0], img.size[1], ext or f".{(img.format or 'png').lower()}"
    except Exception:
        return 0, 0, ext or ".png"


def extract_ocr_text_optional(raw: bytes) -> str:
    """Run local RapidOCR when installed; otherwise return empty string."""
    try:
        from PIL import Image
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return ""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if getattr(img, "n_frames", 1) > 1:
                img.seek(1)
            rgb = img.convert("RGB")
            if max(rgb.size) > 1280:
                ratio = 1280 / max(rgb.size)
                rgb = rgb.resize((max(1, int(rgb.width * ratio)), max(1, int(rgb.height * ratio))))
            arr = np.array(rgb)
        res, _ = RapidOCR()(arr)
        lines = [item[1].strip() for item in (res or []) if len(item) >= 2 and isinstance(item[1], str) and item[1].strip()]
        return "\n".join(lines)[:1000]
    except Exception:
        return ""


async def classify_and_screen_sticker(
    raw: bytes,
    *,
    name: str = "",
    category_hint: str = "",
    ocr_text: str = "",
    llm: Any = None,
    data_uri: str = "",
) -> dict[str, Any]:
    """Screen and classify a candidate sticker before adding it to the catalog."""
    width, height, ext = inspect_image_bytes(raw)
    if not raw or not ext:
        return {"allowed": False, "reasons": ["invalid_image"], "ext": ext}
    text = (ocr_text or "").strip()
    if not text:
        text = extract_ocr_text_optional(raw)
    allowed, reasons = screen_text_for_sticker(
        f"{name}\n{text}", width=width, height=height, size_bytes=len(raw), ext=ext,
    )
    if not allowed:
        return {
            "allowed": False,
            "reasons": reasons,
            "width": width,
            "height": height,
            "ext": ext,
            "ocr_text": text[:240],
        }
    category = normalize_category(category_hint) if category_hint else classify_sticker_text(f"{name} {text}")
    tags: list[str] = []
    emotion = category_label(category) if category != "general" else ""
    if llm is not None and data_uri:
        try:
            note = await llm.describe_sticker(data_uri)
        except Exception:
            note = {}
        if isinstance(note, dict):
            desc = str(note.get("description") or "").strip()
            ok_desc, desc_reasons = screen_text_for_sticker(desc, width=width, height=height, size_bytes=len(raw), ext=ext)
            if not ok_desc:
                return {
                    "allowed": False,
                    "reasons": desc_reasons,
                    "width": width,
                    "height": height,
                    "ext": ext,
                    "ocr_text": (text or desc)[:240],
                }
            if re.search(r"截图|聊天记录|身份证|学号|账单|订单|病历|通知|二维码|付款码|隐私|网页|文档|表格|代码截图", desc):
                return {
                    "allowed": False,
                    "reasons": ["vision_screenshot_or_privacy"],
                    "width": width,
                    "height": height,
                    "ext": ext,
                    "ocr_text": (text or desc)[:240],
                }
            raw_emotion = str(note.get("emotion") or "").strip()
            if raw_emotion and category == "general":
                category = normalize_category(raw_emotion)
            if raw_emotion:
                emotion = raw_emotion
            for t in note.get("tags") or []:
                if isinstance(t, str) and t.strip() and t.strip() not in tags:
                    tags.append(t.strip())
    label = category_label(category)
    if category != "general" and label not in tags:
        tags.insert(0, label)
    if not emotion and category != "general":
        emotion = label
    return {
        "allowed": True,
        "reasons": [],
        "width": width,
        "height": height,
        "ext": ext,
        "category": category,
        "emotion": emotion,
        "tags": tags[:10],
        "ocr_text": text[:240],
    }
