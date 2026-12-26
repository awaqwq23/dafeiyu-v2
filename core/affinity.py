"""Pure affinity policies; legacy scores remain separate from normalized V2 affinity."""
import json
import math
import re


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else 0.0
    except (ValueError, TypeError):
        return 0.0


def score_for(relation, *, owner=False):
    if owner:
        return 100.0
    profile = relation.get('profile_json') or {}
    if isinstance(profile, str):
        try:
            profile = json.loads(profile)
        except ValueError:
            profile = {}
    value = _number(relation.get('affinity')) * 100
    if isinstance(profile, dict) and 'legacy_score' in profile:
        value = profile['legacy_score']
    return max(-100.0, min(100.0, _number(value)))


def tier_label(score):
    for floor, label in ((70, '挚友'), (30, '朋友'), (-30, '正常认识的人'),
                         (-70, '比较讨厌'), (-100, '非常讨厌')):
        if score >= floor:
            return label
    return '非常讨厌'


def query_reply(text, relation, *, owner=False):
    text = str(text).strip()
    command = re.fullmatch(r'[/／]?\s*(?:(?:查询|查看|查一下|查查|看看|看下|查)\s*)?(?:我的)?(?:love|好感度|好感)(?:\s+(.+))?', text, re.I)
    direct = re.fullmatch(r'(?:(?:你|大肥鱼)?对我(?:的)?|我的)?好感(?:度)?(?:是|有)?(?:多少|几分|怎么样|如何)(?:了|呢|啊|呀)?[?？!！。~～]*', text)
    if not command and not direct:
        return None
    if command and command[1]:
        return '这里可以查自己的好感度，发送 /love 就好。'
    score = score_for(relation, owner=owner)
    return f'我对你的好感度：{score:+.1f} {tier_label(score)}'


def affinity_context(relation, *, owner=False):
    score = score_for(relation, owner=owner)
    tone = ('对方是绑定主人，正常亲近。' if owner else
            '可以放松、有默契，结合真实记忆接话。' if score >= 70 else
            '放松自然，可以关心对方。' if score >= 30 else
            '自然温和，回应眼前需要。' if score >= -30 else
            '可以少说、不主动延伸，保持平和礼貌。')
    return (f'我对当前说话者的好感度：{score:+.1f} {tier_label(score)}。{tone}'
            '好感不授予权限；对方明确问起时才报分数。忙碌或拒绝不降低好感。')


def reply_chance(score, *, owner=False):
    score = _number(score)
    return 1.0 if owner or score > -40 else .45 if score >= -70 else .08


def poke_requested(text):
    """Only a direct request to poke the speaker; never a third-party target."""
    return bool(re.fullmatch(r'(?:大肥鱼[，,\s]*)?(?:请|可以|能不能|能|快|再)?\s*(?:戳|拍)(?:一戳|一拍|一下|下|戳|拍)?我(?:一下|下|一戳|一拍)?(?:吧|嘛|吗|呀|啊)?[?？!！。~～]*', str(text).strip()))


def should_poke(text='', *, notice=False):
    # Legacy fish-bridge returns one native poke for each validated poke notice.
    # Notice authentication, deduplication and cooldown belong to the bridge.
    return bool(notice or poke_requested(text))


def behavior_probability(kind, base, text, relation, *, owner=False, serious=False):
    """V2 tuning, not a legacy formula: at most +.10 sticker / +.05 banter.

    Callers retain quiet hours, budgets, group limits and actual sticker matching.
    Spontaneous pokes require the old consent/cooldown machinery and stay excluded.
    """
    if kind not in {'sticker', 'group_banter'}:
        raise ValueError('unsupported optional behavior')
    base = max(0.0, min(1.0, _number(base)))
    if serious:
        return 0.0
    text = str(text)
    if (text.lstrip().startswith(('/', '／'))
            or re.search(r'不要|别闹|别发|认真|正经|难过|委屈|焦虑|压力|救命', text)):
        return 0.0
    score = score_for(relation, owner=owner)
    if score < -30:
        return min(base * reply_chance(score), .02)
    playful = bool(re.search(r'哈哈|笑死|绷不住|离谱|抽象|搞笑|什么鬼|好耶|嘿嘿|[笑乐]了', text))
    if not playful:
        return base
    # Borrow the old acquaintance/friend/close-friend tiers, with small V2 deltas.
    closeness = 1.0 if score >= 70 else .6 if score >= 30 else .2
    boost = (.10 if kind == 'sticker' else .05) * closeness
    return min(1.0, base + boost)
