"""Read public Baidu Tieba thread listings."""

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment

from .base import BrowseItem, SensorResult, clean_text, read_http


class TiebaSensor:
    platform = "tieba"
    feed_url = "https://tieba.baidu.com/f"
    hot_url = "https://tieba.baidu.com/hottopic/browse/topicList?res_type=1"

    async def browse(self, bars=None, limit=4, cookie="") -> SensorResult:
        bars = (bars,) if isinstance(bars, str) else bars or ("steam",)
        # A browse covers one bar, keeping each session to one listing request.
        bar = next((name.strip() for name in bars if name.strip()), "")
        if limit <= 0 or not bar:
            return SensorResult(self.platform, True)
        response = await read_http(self.platform, self.feed_url, cookie=cookie, params={"kw": bar, "ie": "utf-8"})
        if isinstance(response, SensorResult):
            return response
        items = self._threads(response.text, limit)
        if items:
            return SensorResult(self.platform, True, items)
        return await self._hot_threads(bar, limit)

    async def _hot_threads(self, bar, limit):
        response = await read_http(self.platform, self.hot_url)
        if isinstance(response, SensorResult):
            return response
        soup = BeautifulSoup(response.text, "html.parser")
        topics = []
        for link in soup.select("a.topic-text[href]"):
            url = urljoin(self.hot_url, link["href"])
            parts = urlsplit(url)
            if parts.scheme == "https" and parts.netloc == "tieba.baidu.com" and parts.path == "/hottopic/browse/hottopic":
                topics.append((link.get_text(strip=True), url))
        if not topics:
            return SensorResult(self.platform, False, error="贴吧热议榜未返回可读话题")
        _, url = next((item for item in topics if bar.casefold() in item[0].casefold()), topics[0])
        response = await read_http(self.platform, url)
        if isinstance(response, SensorResult):
            return response
        items = self._threads(response.text, limit)
        return (SensorResult(self.platform, True, items) if items else
                SensorResult(self.platform, False, error="贴吧当前话题没有返回可打开的原帖"))

    def _threads(self, html, limit):
        soup = BeautifulSoup(html, "html.parser")
        for comment in soup.find_all(string=lambda node: isinstance(node, Comment)):
            if "thread_list" in comment or "j_th_tit" in comment:
                comment.replace_with(BeautifulSoup(str(comment), "html.parser"))
        items = {}
        for link in soup.select("a.j_th_tit[href], a.th_tit[href], .thread-title a[href], a.track-thread-title[href]"):
            href = link["href"]
            if not re.match(r"^(?:https://tieba\.baidu\.com)?/p/\d+(?:[?#]|$)", href):
                continue
            title = clean_text(link.get_text(" ", strip=True) or link.get("title", ""), 250)
            if not title:
                continue
            card = link.find_parent("li") or link.find_parent(class_=["threadlist", "thread-item"])
            snippet = card.select_one(".threadlist_abs, .thread-snippet, .snippet, .desc") if card else None
            author = card.select_one(".tb_icon_author, .threadlist_author, .author") if card else None
            replies = card.select_one(".threadlist_rep_num, .replies") if card else None
            excerpt = clean_text(snippet.get_text(" ", strip=True), 800) if snippet else ""
            name = (author.get("title") or author.get_text(" ", strip=True)) if author else ""
            name = re.sub(r"^主题作者[:：]\s*", "", name)
            count = re.search(r"\d+", replies.get_text(strip=True).replace(",", "")) if replies else None
            url = urljoin(self.feed_url, href)
            items.setdefault(url, BrowseItem(
                self.platform, title, excerpt[:350], url, author=clean_text(name, 150),
                stats={"replies": int(count.group())} if count else {}, raw_excerpt=excerpt,
            ))
            if len(items) >= limit:
                break
        return list(items.values())
