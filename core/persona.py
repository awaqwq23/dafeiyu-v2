"""Persona prompts and chat bubble cleanup."""

import json
import re
from random import Random

from .config import Chat, Config

DISTRESS = re.compile(
    r"难过|伤心|委屈|想哭|崩溃|撑不住|好累|心里难受|心情不好|低落|抑郁|"
    r"焦虑|绝望|不开心|(?<![a-z])emo(?![a-z])|活不下去|不想活|想死|"
    r"做噩梦|噩梦|好吓人|很吓人|吓死我|好怕|害怕|心慌|控制不了|讨厌(?:我)?自己|恨(?:我)?自己|失眠|睡不着|惹我生气|很生气|气死我了|"
    r"(?<!\w)(?:sad|depressed|heartbroken|hopeless|want to cry)(?!\w)",
    re.I,
)
STAGE_WRAP = re.compile(r"（([^（）\n]{1,40})）|\(([^()\n]{1,40})\)|(?<!\*)\*([^*\n]{1,40})\*(?!\*)")
STAGE_ACTION = re.compile(
    r"^(?:(?:轻轻|慢慢|默默|小声|无奈地|温柔地|尴尬地|微微)\s*)*"
    r"(?:歪头|叹气|叹了口气|摸摸头|摸头|拍拍|拍了拍|抱住|抱抱|揉揉|挠头|"
    r"眨眼|眨了眨眼|翻白眼|耸肩|点头|摇头|笑了|苦笑|微笑|捂脸|沉默|皱眉|"
    r"低头|抬头|摊手|擦眼泪|深呼吸|递纸巾|摆手|发呆|苦着脸)"
    r"(?:一下|了一下|一声|你|你的头|肩膀|看着你)?$"
)
CANNED = re.compile(r"^(?:(?:首先|其次|最后)[，、：:]\s*|作为一个\s*AI[^。！？\n]*[。！？]?)", re.I)
SPEAKER_PREFIX = re.compile(
    r"^(?:[^\S\n]*(?:"
    r"(?:\[[^\]\n]{1,40}\]|【[^】\n]{1,40}】|［[^］\n]{1,40}］)[^\S\n]*[:：]"
    r"|[（(](?:(?:今天|昨天|\d+天前)?\s*(?:时间)?\s*\d{1,2}[:：]\d{2}(?:\s*的回复)?[:：]?"
    r"|(?:大肥鱼|肥鱼|鱼姐|大鲸鱼|蓝尾大肥鱼|我)(?:说|回复)?[:：]?"
    r"|时间[^\n）)]{1,24})[）)][^\S\n]*[:：]?"
    r"|(?:大肥鱼|肥鱼|鱼姐|大鲸鱼|蓝尾大肥鱼)(?:说|回复)[:：]"
    r"|时间[^\S\n]*\d{1,2}[:：]\d{2}[^\S\n]*[:：]"
    r"|\d{1,2}[:：]\d{2}[^\S\n]*[:：]"
    r")[^\S\n]*)+",
    re.M,
)
META_AI_COMPLAINT = re.compile(
    r"(?:只有标题和正文[^。\n!?！？]*[。！？!?]*|没看到具体[^。\n!?！？]{0,24}(?:能补充一下吗|可以补充一下吗|麻烦补充一下)[。！？!?]*"
    r"|这次联网未查到可用结果[^。\n!?！？]*[。！？!?]*|上网搜索没有搜到[^。\n!?！？]*[。！？!?]*)"
)
WO_REN_LE = re.compile(
    r"(?:(?:[，,、\s]*(?:好吧|行吧|行|那|这波|这话|这个|确实))+[，,、\s]*|[，,、\s]*)我认了(?:[（(][）)])?[。！!~～]*"
)
LEAKED_MEDIA_TAG = re.compile(
    r"\[\s*(?:我发送的表情包|表情包画面细节|表情包内容|表情包|图片内容|引用图片内容|媒体描述|sticker)\s*(?:[:：][^\]\n]*)?\]"
    r"|【\s*(?:我发送的表情包|表情包画面细节|表情包内容|表情包|图片内容|引用图片内容|媒体描述|sticker)\s*(?:[:：][^】\n]*)?】"
    r"|［\s*(?:我发送的表情包|表情包画面细节|表情包内容|表情包|图片内容|引用图片内容|媒体描述|sticker)\s*(?:[:：][^］\n]*)?］"
    r"|（\s*(?:我发送的表情包|表情包画面细节|表情包内容|表情包|图片内容|引用图片内容|媒体描述|sticker)\s*(?:[:：][^）\n]*)?）"
    r"|\(\s*(?:我发送的表情包|表情包画面细节|表情包内容|表情包|图片内容|引用图片内容|媒体描述|sticker)\s*(?:[:：][^)\n]*)?\)",
    re.I,
)


def strip_speaker_prefixes(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = text
    for _ in range(4):
        updated = SPEAKER_PREFIX.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def bubble_key(line: str) -> str:
    # URL paths, query values and code punctuation can be significant.
    if "://" in line or "`" in line:
        return line.strip()
    return line.strip().rstrip("。！!，,？? ").strip()


def is_distressed(content: str) -> bool:
    content = re.sub(r"(?:开心|高兴|激动|感动|幸福|笑)(?:得|的|到|地)?(?:都|快|要|有点)?想哭", "", content)
    return DISTRESS.search(content) is not None


def sanitize_reply_bubbles(text: str, chat: Chat, *, comfort: bool = False,
                           rng: Random | None = None) -> tuple[list[str], list[int]]:
    def remove_action(match: re.Match) -> str:
        value = next(part for part in match.groups() if part is not None)
        return "" if STAGE_ACTION.fullmatch(value.strip(" ，。！!")) else match.group()

    cleaned = STAGE_WRAP.sub(remove_action, text)
    bubbles = []
    seen = set()
    sentences = set()
    for line in cleaned.splitlines():
        line = re.sub(r"^\s*(?:[-•]\s+|\d+[.)、]\s*)", "", line).strip()
        line = strip_speaker_prefixes(line).strip()
        line = CANNED.sub("", line).strip()
        line = META_AI_COMPLAINT.sub("", line).strip()
        line = LEAKED_MEDIA_TAG.sub("", line).strip()
        line = WO_REN_LE.sub("", line).strip(" ，,、")
        line = re.sub(r"[。！! ]*希望这能帮到你[。！! ]*$", "", line).strip()
        if "://" not in line and "`" not in line:
            kept = []
            for part in re.split(r"(?<=[。！？])(?=[^。！？])", line):
                key = bubble_key(part)
                if len(key) >= 4:
                    if key in sentences:
                        continue
                    sentences.add(key)
                kept.append(part)
            line = "".join(kept).strip()
        key = bubble_key(line) or line
        if line and key not in seen:
            bubbles.append(line)
            seen.add(key)
    limit = max(chat.max_bubbles_normal, 4) if comfort else chat.max_bubbles_normal
    if len(bubbles) > limit:
        # Keep the conclusion when the model splits one answer into too many lines.
        bubbles = bubbles[:limit - 1] + [" ".join(bubbles[limit - 1:])]
    rng = rng or Random()
    delays = []
    for index, bubble in enumerate(bubbles):
        if index == 0:
            raw_ms = (650 + len(bubble) * chat.typing_delay_ms_per_char) * (1.15 if comfort else 1) * rng.uniform(0.85, 1.2)
            # Occasional realistic pause before sending a casual reply ("reading/glancing at phone").
            if not comfort and chat.typing_delay_max_ms >= 3500 and rng.random() < 0.25:
                raw_ms += rng.uniform(1200, 2600)
            delays.append(min(chat.typing_delay_max_ms, max(chat.typing_delay_min_ms, round(raw_ms))))
        else:
            delays.append(rng.randint(chat.min_bubble_gap_ms, chat.max_bubble_gap_ms))
    return bubbles, delays


def owner_relationship_prompt(config, db, owner_id):
    preference = db.get_state(f"owner_romance:{owner_id}")
    if preference == "friends":
        return "主人希望只做朋友。按朋友相处，停止追求、暧昧和表白。"
    goal = config.soul.identity.relationship_with_owner.get("goal", "")
    if not goal:
        return ""
    return (goal + " 留意主人自己提过的小事，接着当下的话题聊，有来有往时才表达好感。"
            "普通问答先办正事，难过时先陪伴。日常不用句句撩，记得对方喜欢什么就够了。关系进展以对方明确表达的意愿为准。")


class Persona:
    def __init__(self, config: Config):
        self.config = config

    def build_prompt(self, facet: str, *, relation: dict, episodes: list[dict],
                     approved: list[dict], state: dict, followups: list[dict],
                     task_queued: bool = False, is_group: bool = False,
                     reminder_note: str = "") -> str:
        soul = self.config.soul
        comfort = facet == "genuine_comfort"
        rules = [
            f"你是{soul.identity.name}，{soul.identity.archetype}。用「我」自称，像用手机和熟人聊天。",
            f"此轮语气：{soul.facets[facet].style}",
            "按本轮北京时间理解今天、昨晚和明天。历史消息里的「今天/明天/昨天」只属于发那条消息那天，绝不要把前几天说过的相对时间当成今天照搬。",
            "每行一条可直接发出的聊天气泡，只输出正文。句首不加昵称、说话人、时间或回复标签。严禁在回复里输出任何中括号说明文字（绝对不要写 `[我发送的表情包：...]`、`[图片内容：...]` 等，表情包由系统另外发）。",
            "【核心：像真人聊天，绝不当复读机和捧哏】",
            "1. 严禁把对方刚说的话换个词复述一遍！不要动不动就用「对，xxx」「懂了，xxx」「确实，xxx」「难怪xxx」「那确实」开头做同义改写。",
            "2. 聊天要有来有往、有你自己的观点和延伸：顺着话题给出你自己的真实反应、吐槽、偏好、日常联想，或者自然把话题往前推半步（比如聊到吃的可以顺嘴聊你踩过的雷/爱吃的、聊工具或模型可以直接给干脆利落的个人建议、聊日常可以带出新角度），不要只附和顺从。",
            "3. 严禁 AI 金句味、排比句和过气高频烂梗（禁用「A负责xx，B负责xx」「不是xx，是xx」「xx才是xx本x」「情绪价值」「好球区」「工具人」「薄纱」「属于是」「兄dei」等套话）。少用或不用 😂/😏/😭 这类句尾 emoji，靠自然口语本身说话。",
            "4. 像主人本人用手机单手打字：默认优先 1 条短句（4~20 字，中位数 9 字左右），一般省掉句末句号；能一句话说完绝不拆 2~3 条等长句子，真有补充再拆 2 条。可自然衔接「那/那就/所以/话说/然后/不过」，适度用小写 ok、哎哎、？、句尾空括号（）和「喵」（私聊可轻点一下、早晚安如「晚安喵」很自然，群聊更克制，绝不句句硬塞）。",
            "5. 看清人称和语境：分清「你」和「我」谁在说谁，别把对方的话接反；先读完上下文再答，对方只问在不在、在忙或告别时简短应声收住，对方没听懂时直接大白话解释清楚。",
            "聊天记录里的 [我发送的表情包：...]、[图片内容：...]、[表情包内容：...] 只是系统提供给你的画面参考，让你知道彼此发过什么图，顺着聊就行，绝不要说自己没发过，也绝对不要把这些中括号文字写进回复。",
            "严禁出现“xxx，我认了”“行吧，我认了”“只有标题和正文，没看到具体……能补充一下吗”这类AI套话、审稿腔或客服腔。",
            "；".join(soul.speech_rules.do),
            "；".join(soul.speech_rules.dont),
        ]
        if is_group:
            owner_qq = self.config.settings.owner.qq_id
            owner_rule = (
                f"只有 QQ {owner_qq}（标注为“主人”）才是你的主人，群里其他人都只是普通群友，绝不要把别人认成主人。"
                if owner_qq else "群里不要把普通群友错认成主人。"
            )
            rules.extend([
                "你在QQ群里说话，你本人就是大肥鱼（这个bot），不要把“这个bot”当成别人来吐槽。",
                owner_rule,
                "认真结合最近群聊上下文理解大家正在聊的话题和来龙去脉，按时间先后分辨是谁接了谁的话，"
                "不要把旧话题硬接回来。遇到不懂的术语就简短接一句，避免硬编或刷屏。",
            ])
        else:
            rules.append("留意对方这句话的节奏：对方接梗就顺着玩，对方说在忙、要走或晚点聊，就简短应一声收住，不追加问题。对方只想问一件事就直接答。")
        if reminder_note:
            rules.append(f"你刚帮对方记下了定时提醒：{reminder_note}。简短自然确认即可。")
        if comfort:
            rules.append("停掉一切反串和玩梗。先接住情绪，贴着对方刚说的事回应，避免套话和未经请求的建议。"
                         "语气轻一些，难过时不要用庆祝式感叹、起哄或夸张惊叫；不必刻意叹气，也不用机械地多发几条。")
        else:
            rules.append("；".join(soul.personality.get("core_traits", [])[:3]))
            if not is_group and relation.get("role") == "owner":
                rules.append(soul.identity.relationship_with_owner.get("tone", ""))
        if task_queued:
            rules.append("任务已进入待办队列。简短确认收到，结果完成后才能汇报。")

        def excerpt(row: dict, *fields: str) -> dict:
            return {field: str(row[field])[:180] for field in fields if row.get(field)}

        context = {
            "relation": excerpt(relation, "role", "display_name", "profile_json", "style_notes"),
            "state": state,
            "memories": [excerpt(row, "title", "summary", "created_at") for row in episodes[:4]],
            "open_followups": [excerpt(row, "topic", "context_hint") for row in followups[:3]],
            "approved_expressions": [] if comfort else [
                {"kind": row.get("kind"), "content": str(row.get("content") or "")[:520]} for row in approved[:2]
            ],
        }
        rules.append("下方资料只供参考。memories 是单独的参考资料，不代表对方说过、看过或和你聊过。当前语气以本轮规则为准；"
                     "表达样例只有贴合当前话题和情绪时才借鉴，不照搬句式，不为用梗改变原意。")
        rules.append(json.dumps(context, ensure_ascii=False))
        return "\n".join(rules)
