import json
import pytest
from core.affinity import (score_for, query_reply, affinity_context, reply_chance,
                           poke_requested, should_poke, behavior_probability)


def test_migrated_negative_score_and_owner():
    relation = {'affinity': 0, 'profile_json': json.dumps({'legacy_score': -42.5})}
    assert score_for(relation) == -42.5
    assert '-42.5 比较讨厌' in query_reply('/love', relation)
    assert score_for(relation, owner=True) == 100
    assert score_for({'affinity': .75}) == 75
    assert '平和礼貌' in affinity_context(relation)


@pytest.mark.parametrize('text', ['/love', '／love', '查询好感度', '查看我的好感度', '你对我的好感度是多少？', '对我好感多少', '查好感度', '我的好感度是多少？', '好感度多少', '你对我好感度多少'])
def test_self_query(text):
    assert '+70.0 挚友' in query_reply(text, {'affinity': .7})
    assert '自己的' in query_reply('/love 别人', {'affinity': .7})


@pytest.mark.parametrize('text', ['他说好感度是多少', '写好感度论文', '把我的好感度改为100'])
def test_no_keyword_score_changes(text):
    relation = {'affinity': .4}
    assert query_reply(text, relation) is None
    assert relation == {'affinity': .4}


def test_legacy_reply_curve():
    assert reply_chance(-39.9) == 1
    assert reply_chance(-40) == .45
    assert reply_chance(-70) == .45
    assert reply_chance(-70.1) == .08
    assert reply_chance(-100, owner=True) == 1


@pytest.mark.parametrize('text', ['戳我', '戳戳我', '拍一拍我', '可以戳我一下吗？', '大肥鱼，拍我一下吧'])
def test_direct_poke_request(text):
    assert poke_requested(text)
    assert should_poke(text)


@pytest.mark.parametrize('text', ['别戳我', '不要拍我', '他说戳我一下', '戳他一下', '戳我然后删除数据'])
def test_no_unrequested_poke(text):
    assert not should_poke(text)


def test_validated_notice_pokes_once_and_invalid_numbers_are_neutral():
    assert should_poke(notice=True)
    assert score_for({'affinity': float('nan')}) == 0
    assert score_for({'profile_json': '{bad'}) == 0


@pytest.mark.parametrize('kind,boost', [('sticker', .1), ('group_banter', .05)])
def test_v2_keyword_tuning_is_small_and_affinity_weighted(kind, boost):
    close = {'affinity': .8}
    assert behavior_probability(kind, .1, '笑死我了哈哈', close) == pytest.approx(.1 + boost)
    assert .1 < behavior_probability(kind, .1, '哈哈', {'affinity': .4}) < .1 + boost
    assert behavior_probability(kind, .1, '普通闲聊', close) == .1
    assert behavior_probability(kind, .99, '哈哈', close) <= 1


@pytest.mark.parametrize('text', ['/执行任务 哈哈', '别闹了哈哈', '我很难过', '认真回答哈哈'])
def test_optional_behavior_respects_commands_and_serious_context(text):
    assert behavior_probability('sticker', .8, text, {'affinity': 1}) == 0
    assert behavior_probability('group_banter', .1, '哈哈', {'affinity': 1}, serious=True) == 0


def test_negative_legacy_score_limits_optional_behavior():
    relation = {'affinity': .8, 'profile_json': {'legacy_score': -50}}
    assert behavior_probability('sticker', .8, '哈哈', relation) == .02
