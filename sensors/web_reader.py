"""Extract article text over HTTP, with optional headless rendering."""

import asyncio

from bs4 import BeautifulSoup

from .base import (
    BrowseItem, SensorResult, clean_text, page_risk, platform_for_url,
    read_http, risk_result, valid_http_url,
)


class WebReader:
    platform = "web"

    def __init__(self, enable_headless_playwright=False, playwright_timeout_sec=25):
        self.enable_headless_playwright = enable_headless_playwright
        self.playwright_timeout_sec = playwright_timeout_sec
        self._browser_slot = asyncio.Semaphore(1)

    async def fetch_url(self, url, *, cookie="") -> SensorResult:
        if not valid_http_url(url):
            return SensorResult(self.platform, False, error="无效的网页地址")
        platform = platform_for_url(url)
        response = await read_http(platform, url, cookie=cookie)
        if isinstance(response, SensorResult):
            return response
        final_url = str(response.url)
        result = self._extract(platform, response.text, final_url)
        if result.ok or not self.enable_headless_playwright:
            return result
        return await self._render(platform, final_url)

    @staticmethod
    def _extract(platform, html, url):
        soup = BeautifulSoup(html, "html.parser")
        title = clean_text(soup.title.get_text(" ", strip=True), 250) if soup.title else ""
        for node in soup.find_all(["script", "style", "noscript", "nav", "header", "footer", "aside", "title"]):
            node.decompose()
        main = soup.find("main") or soup.find("article") or soup.body or soup
        excerpt = clean_text(main.get_text(" ", strip=True))
        if not excerpt:
            return SensorResult(platform, False, error="网页没有可读正文")
        item = BrowseItem(platform, title or url, excerpt[:400], url, raw_excerpt=excerpt)
        return SensorResult(platform, True, [item])

    async def _render(self, platform, url):
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            return SensorResult(platform, False, error="Playwright 不可用")

        alert = None

        async def check_navigation(route):
            nonlocal alert
            request = route.request
            if request.is_navigation_request():
                alert = alert or page_risk(200, "", request.url)
                if alert or not valid_http_url(request.url):
                    await route.abort()
                    return
            await route.continue_()

        async with self._browser_slot:
            try:
                async with async_playwright() as playwright:
                    browser = None
                    last_exc = None
                    for launch_kwargs in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
                        try:
                            browser = await playwright.chromium.launch(headless=True, **launch_kwargs)
                            break
                        except Error as exc:
                            last_exc = exc
                            msg = str(exc).lower()
                            if "executable doesn't exist" not in msg and "not found" not in msg:
                                raise
                    if browser is None:
                        raise last_exc
                    try:
                        page = await browser.new_page(service_workers="block")
                        await page.route("**/*", check_navigation)
                        response = await page.goto(url, timeout=self.playwright_timeout_sec * 1000)
                        status = response.status if response else 200
                        html = await page.content()
                        final_url = page.url
                    finally:
                        await browser.close()
            except (Error, OSError, NotImplementedError) as exc:
                if alert:
                    return risk_result(platform, alert)
                return SensorResult(platform, False, error=type(exc).__name__)
        alert = alert or page_risk(status, html, final_url)
        if alert:
            return risk_result(platform, alert)
        if status >= 400:
            return SensorResult(platform, False, error=f"HTTP {status}")
        return self._extract(platform, html, final_url)
