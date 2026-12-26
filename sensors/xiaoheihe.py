"""Read the public Xiaoheihe community through its own web page."""

from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .base import BROWSER_SLOT, BrowseItem, SensorResult, clean_text, detect_risk_signals, page_risk, read_http, risk_result


class XiaoheiheSensor:
    platform = "xiaoheihe"
    feed_url = "https://www.xiaoheihe.cn/app/topic/link"

    async def browse(self, keywords=None, limit=4, cookie="") -> SensorResult:
        if limit <= 0:
            return SensorResult(self.platform, True)
        response = await read_http(self.platform, self.feed_url, cookie=cookie)
        if isinstance(response, SensorResult):
            return response
        soup = BeautifulSoup(response.text, "html.parser")
        terms = (keywords,) if isinstance(keywords, str) else keywords or ()
        terms = [term.strip().casefold() for term in terms if term.strip()]
        items = {}
        links = soup.select(
            "article a[href], .article-item a[href], .post-item a[href], "
            "a[href*='/app/topic/link/'], a[href*='/maxnews/app/share/detail/']"
        )
        if not links:
            return await self._read_browser_feed(terms, limit)
        for link in links:
            url = urljoin(str(response.url), link["href"])
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if parsed.scheme != "https" or not (host == "xiaoheihe.cn" or host.endswith(".xiaoheihe.cn")):
                continue
            heading = link.select_one("h1, h2, h3, .title")
            title = clean_text((heading or link).get_text(" ", strip=True) or link.get("title", ""), 250)
            if not title:
                continue
            card = link.find_parent("article") or link.find_parent(class_=["article-item", "post-item"])
            snippet = card.select_one("p, .summary, .snippet, .description") if card else None
            excerpt = clean_text(snippet.get_text(" ", strip=True), 800) if snippet else ""
            if terms and not any(term in f"{title} {excerpt}".casefold() for term in terms):
                continue
            items.setdefault(url, BrowseItem(self.platform, title, excerpt[:350], url, raw_excerpt=excerpt))
            if len(items) >= limit:
                break
        return SensorResult(self.platform, True, list(items.values()))

    async def _read_browser_feed(self, terms, limit):
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            return SensorResult(self.platform, False, error="小黑盒动态列表需要浏览器运行环境")

        try:
            async with BROWSER_SLOT, async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    page = await browser.new_page(service_workers="block")
                    try:
                        async with page.expect_response(
                            lambda response: response.request.method == "GET"
                            and urlsplit(response.url).hostname == "api.xiaoheihe.cn"
                            and urlsplit(response.url).path == "/bbs/app/feeds",
                            timeout=16000,
                        ) as feed:
                            await page.goto(self.feed_url, wait_until="domcontentloaded", timeout=12000)
                        response = await feed.value
                        alert = detect_risk_signals(response.status, "", response.url)
                        if alert:
                            return risk_result(self.platform, alert)
                        payload = await response.json()
                    except Error:
                        alert = page_risk(200, await page.content(), page.url)
                        if alert:
                            return risk_result(self.platform, alert)
                        raise
                finally:
                    await browser.close()
        except (Error, OSError, ValueError):
            return SensorResult(self.platform, False, error="小黑盒官方网页暂未返回可用的动态列表")

        if not isinstance(payload, dict) or payload.get("status") != "ok":
            message = str(payload.get("msg") or payload.get("message") or "") if isinstance(payload, dict) else ""
            alert = detect_risk_signals(200, message, self.feed_url)
            return risk_result(self.platform, alert) if alert else SensorResult(
                self.platform, False, error="小黑盒动态列表返回异常",
            )
        data = payload.get("result")
        rows = data.get("links") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return SensorResult(self.platform, False, error="小黑盒动态列表格式异常")
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            target = str(row.get("linkid") or "")
            title = clean_text(str(row.get("title") or ""), 250)
            excerpt = clean_text(str(row.get("description") or ""), 1200)
            if not target.isascii() or not target.isdigit() or not title:
                continue
            if terms and not any(term in f"{title} {excerpt}".casefold() for term in terms):
                continue
            url = row.get("share_url") or ""
            parts = urlsplit(url) if isinstance(url, str) else urlsplit("")
            if (parts.scheme != "https" or parts.username is not None or
                    parts.hostname not in {"www.xiaoheihe.cn", "api.xiaoheihe.cn", "xiaoheihe.cn"}):
                url = f"https://www.xiaoheihe.cn/app/topic/link/{target}"
            items.append(BrowseItem(self.platform, title, excerpt[:400], url, raw_excerpt=excerpt, target_id=target))
            if len(items) >= limit:
                break
        return SensorResult(self.platform, True, items)
