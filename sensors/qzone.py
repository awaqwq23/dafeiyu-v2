"""Send a specific QQ Space reply and verify it on the original post."""

import json
import re
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

import httpx


DETAIL_URL = "https://h5.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msgdetail_v6"
REPLY_URL = "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_re_feeds"


def load_qzone_session(data_dir, bot_qq):
    try:
        data = json.loads((Path(data_dir) / "accounts" / "qzone_session.json").read_text(encoding="utf-8-sig"))
        if data.get("qq") != bot_qq:
            return {}
        cookies = {name: morsel.value for name, morsel in SimpleCookie(data.get("cookie", "")).items()}
        if cookies.get("p_uin", "").lstrip("o0") == bot_qq and cookies.get("p_skey"):
            return cookies
    except (OSError, ValueError, AttributeError, TypeError, CookieError):
        pass
    return {}


def _payload(response):
    response.raise_for_status()
    try:
        return response.json()
    except ValueError:
        callback = re.search(r"(?:frameElement\.callback|_Callback)\(\s*", response.text)
        return json.JSONDecoder().raw_decode(response.text, callback.end())[0] if callback else {}


def _comment_id(row):
    return str(row.get("id") or row.get("commentId") or row.get("commentid") or "")


class QzoneReplies:
    def __init__(self, cookies, *, transport=None):
        self.cookies = cookies
        self.transport = transport

    def _token(self):
        value = 5381
        for char in self.cookies["p_skey"]:
            value = (value * 33 + ord(char)) & 0x7fffffff
        return value

    def _client(self, qq):
        return httpx.AsyncClient(cookies=self.cookies, transport=self.transport, timeout=12,
                                 follow_redirects=False, headers={"Origin": "https://user.qzone.qq.com",
                                                                 "Referer": f"https://user.qzone.qq.com/{qq}"})

    async def _comments(self, client, qq, tid, token):
        response = await client.get(DETAIL_URL, params={"uin": qq, "tid": tid, "g_tk": token,
            "format": "json", "code_version": 1, "need_private_comment": 1})
        payload = _payload(response)
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            return None
        body = payload.get("data", payload)
        if not isinstance(body, dict) or str(body.get("uin")) != qq or str(body.get("tid")) != tid:
            return None
        comments = body.get("commentlist", body.get("comments"))
        return [row for row in comments if isinstance(row, dict)] if isinstance(comments, list) else []

    async def comments(self, qq, tid):
        try:
            async with self._client(qq) as client:
                rows = await self._comments(client, qq, tid, self._token())
            if rows is not None:
                return {"ok": True, "items": [{"id": _comment_id(row), "name": str(row.get("name") or "")[:80],
                                               "content": str(row.get("content") or "")[:240]}
                                              for row in rows if _comment_id(row).isdigit()]}
        except (httpx.HTTPError, ValueError):
            pass
        return {"ok": False, "error": "无法确认这条说说，请检查编号和空间登录。"}

    async def reply(self, qq, tid, parent_id, content):
        if self.cookies.get("p_uin", "").lstrip("o0") != qq or not self.cookies.get("p_skey"):
            return {"ok": False, "error": "请使用当前机器人的 QQ 空间网页会话。"}
        token = self._token()
        uncertain = {"ok": False, "uncertain": True, "error": "没有读回确认该回复，请先在 QQ 空间核对。"}
        async with self._client(qq) as client:
            try:
                rows = await self._comments(client, qq, tid, token)
            except (httpx.HTTPError, ValueError):
                return {"ok": False, "error": "QQ 空间暂时无法核对原评论。"}
            parent = next((row for row in (rows or []) if _comment_id(row) == parent_id), {})
            author = str(parent.get("uin") or "")
            if not re.fullmatch(r"[0-9]{4,16}", author):
                return {"ok": False, "error": "这条评论不在已核实的说说里。"}
            nickname = re.sub(r"[{},]", "", str(parent.get("name") or author))[:60]
            text = f"@{{uin:{author},nick:{nickname},auto:1}}{content}"
            data = {"topicId": f"{qq}_{tid}__1", "uin": qq, "hostUin": qq, "feedsType": 100,
                    "inCharset": "utf-8", "outCharset": "utf-8", "content": text, "format": "fs",
                    "plat": "qzone", "source": "ic", "platformid": 52, "ref": "feeds",
                    "commentId": parent_id, "commentUin": author, "richtype": "", "richval": "", "paramstr": "1"}
            try:
                response = await client.post(REPLY_URL, params={"g_tk": token}, data=data)
                payload = _payload(response)
                if not isinstance(payload, dict) or "code" not in payload:
                    return uncertain
                if str(payload["code"]) != "0":
                    return {"ok": False, "error": "QQ 空间拒绝了回复，请在网页登录页检查。"}
                body = payload.get("data", payload)
                receipt = _comment_id(body) if isinstance(body, dict) else ""
                if not receipt:
                    return uncertain
                current = await self._comments(client, qq, tid, token)
            except (httpx.HTTPError, ValueError):
                return uncertain
            parent = next((row for row in (current or []) if _comment_id(row) == parent_id), {})
            replies = parent.get("replylist", parent.get("replies"))
            if isinstance(replies, list) and any(
                isinstance(row, dict) and _comment_id(row) == receipt and str(row.get("uin")) == qq
                and str(row.get("content") or "").strip() in {content, text} for row in replies
            ):
                return {"ok": True, "receipt_id": receipt}
            return uncertain
