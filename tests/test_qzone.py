import asyncio

import httpx


def test_reply_uses_only_verified_space_and_reads_back_the_reply():
    from sensors.qzone import QzoneReplies

    calls = []
    parent = {"id": "41", "uin": "12345", "name": "好友", "content": "原评论"}

    def respond(request):
        calls.append(request.method)
        if request.method == "POST":
            from urllib.parse import parse_qs

            fields = parse_qs(request.content.decode())
            assert fields["commentId"] == ["41"] and fields["commentUin"] == ["12345"]
            return httpx.Response(200, json={"code": 0, "data": {"commentId": "58"}})
        if len(calls) == 3:
            parent["replylist"] = [{"id": "58", "uin": "98765", "content": "已收到"}]
        return httpx.Response(200, json={"code": 0, "uin": 98765, "tid": "post1", "commentlist": [parent]})

    client = QzoneReplies({"p_uin": "o098765", "p_skey": "fixture"}, transport=httpx.MockTransport(respond))
    assert asyncio.run(client.reply("98765", "post1", "41", "已收到")) == {"ok": True, "receipt_id": "58"}
    assert calls == ["GET", "POST", "GET"]
    assert not asyncio.run(client.reply("54321", "post1", "41", "已收到"))["ok"]
    assert calls == ["GET", "POST", "GET"]
