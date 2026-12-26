"""Read public Bilibili recommendations or one explicit search."""

import re

from bs4 import BeautifulSoup

from .base import BrowseItem, RiskAlert, SensorResult, clean_text, detect_risk_signals, read_http, risk_result


class BilibiliSensor:
    platform = "bilibili"
    base_url = "https://api.bilibili.com"

    async def browse(self, keywords=None, limit=5, cookie="") -> SensorResult:
        if limit <= 0:
            return SensorResult(self.platform, True)
        query = (keywords if isinstance(keywords, str) else " ".join(keywords or ())).strip()
        path, params = "/x/web-interface/popular", {"ps": 10, "pn": 1}
        if query:
            path, params = "/x/web-interface/search/type", {
                "search_type": "video", "keyword": query, "page": 1,
            }
        response = await read_http(self.platform, self.base_url + path, params=params, cookie=cookie,
                                   referer="https://www.bilibili.com/")
        if isinstance(response, SensorResult):
            return response
        try:
            payload = response.json()
            code = payload.get("code")
            if code in {-352, -412, "-352", "-412", -101, "-101"}:
                alert = RiskAlert(self.platform, f"Bilibili {code}", "B站要求验证或登录，请在控制台检查。")
                return risk_result(self.platform, alert)
            alert = detect_risk_signals(response.status_code, str(payload.get("message") or ""), str(response.url))
            if alert:
                return risk_result(self.platform, alert)
            if code not in (0, "0"):
                return SensorResult(self.platform, False, error="B站 API 返回错误")
            rows = (payload.get("data") or {}).get("result" if query else "list") or []
        except (AttributeError, TypeError, ValueError):
            return SensorResult(self.platform, False, error="B站响应格式异常")
        if not isinstance(rows, list):
            return SensorResult(self.platform, False, error="B站内容列表格式异常")
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            bvid = str(row.get("bvid") or "")
            title = _clean(row.get("title"), 250)
            if not re.fullmatch(r"BV[a-zA-Z0-9]+", bvid) or not title:
                continue
            reason, owner, stats = (_mapping(row.get(key)) for key in ("rcmd_reason", "owner", "stat"))
            excerpt = _clean(row.get("desc") or row.get("description"), 1200)
            items.append(BrowseItem(
                self.platform, title, _clean(reason.get("content"), 400) or excerpt[:400],
                f"https://www.bilibili.com/video/{bvid}",
                author=_clean(owner.get("name") or row.get("author"), 150),
                stats={key: count for key, count in {
                    "view": stats.get("view", row.get("play")),
                    "like": stats.get("like", row.get("like")),
                }.items() if isinstance(count, (int, str))},
                raw_excerpt=excerpt,
            ))
            if len(items) >= limit:
                break
        return SensorResult(self.platform, True, items)


def _clean(text, limit):
    return clean_text(BeautifulSoup(str(text or ""), "html.parser").get_text(), limit)


def _mapping(value):
    return value if isinstance(value, dict) else {}
