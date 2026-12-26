from core.persona import is_distressed, sanitize_reply_bubbles
from core.config import Config


def test_positive_tears_do_not_hide_independent_distress():
    for text in ("开心得想哭", "感动到想哭了", "终于上岸了，高兴得想哭", "笑得想哭"):
        assert not is_distressed(text)
    assert is_distressed("开心得想哭，可是想起昨天还是很委屈")
    assert is_distressed("我好累，真的撑不住了")


def test_bubble_limit_keeps_the_answer_conclusion():
    chat = Config().settings.chat.model_copy(update={"max_bubbles_normal": 2})
    bubbles, delays = sanitize_reply_bubbles("先保存文件。\n再重启服务。\n最后检查状态。", chat)
    assert bubbles == ["先保存文件。", "再重启服务。 最后检查状态。"]
    assert len(delays) == 2
