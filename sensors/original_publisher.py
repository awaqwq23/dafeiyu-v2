"""Publish original text through official editors, requiring a server receipt.

Only the final click crosses the submission boundary. Any failure after that
point is uncertain and must be reconciled by the owner before another attempt.
"""

from contextlib import asynccontextmanager
import json
import re
from urllib.parse import parse_qs, quote, urlsplit

from .base import BROWSER_SLOT, detect_risk_signals


DOMAINS = {'bilibili': 'bilibili.com', 'xiaoheihe': 'xiaoheihe.cn', 'tieba': 'baidu.com'}
START_URLS = {'bilibili': 'https://t.bilibili.com/',
              'xiaoheihe': 'https://www.xiaoheihe.cn/app/bbs/home'}


def _official(platform, url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        domain = DOMAINS[platform]
        return (parsed.scheme == 'https' and not parsed.username and not parsed.password
                and (host == domain or host.endswith('.' + domain)))
    except (ValueError, KeyError):
        return False


def _publication_response(platform, response):
    if response.request.method != 'POST' or not _official(platform, response.url):
        return False
    path = urlsplit(response.url).path.rstrip('/')
    if platform == 'bilibili':
        return path == '/x/dynamic/feed/create/dyn'
    if platform == 'tieba':
        return path in {'/c/c/thread/add_pc', '/f/commit/thread/add'}
    if path != '/bbs/app/api/link/post':
        return False
    raw = getattr(response.request, 'post_data', '') or ''
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        data = {key: values[-1] for key, values in parse_qs(raw).items()}
    # The official editor uses the same endpoint with draft/edit flags.
    return isinstance(data, dict) and not any(str(data.get(key, '')).lower() in {'1', 'true'}
                                            for key in ('draft', 'edit'))


def _receipt(platform, payload):
    if not isinstance(payload, dict):
        return ''
    if platform == 'xiaoheihe':
        success = payload.get('status') == 'ok'
        data = payload.get('result') or {}
        keys = ('link_id', 'linkid')
    else:
        code = payload.get('code') if platform == 'bilibili' else payload.get('error_code', payload.get('no'))
        success = str(code) == '0'
        data = payload.get('data') or {}
        keys = ('dyn_id', 'dyn_id_str') if platform == 'bilibili' else ('tid', 'thread_id')
    if not success or not isinstance(data, dict):
        return ''
    for item in (data, data.get('link'), data.get('thread'), payload if platform != 'bilibili' else None):
        if isinstance(item, dict):
            for key in keys:
                result = str(item.get(key, ''))
                if re.fullmatch(r'[1-9][0-9]*', result):
                    return result
    return ''


def _receipt_url(platform, receipt):
    return {'bilibili': f'https://www.bilibili.com/opus/{receipt}',
            'xiaoheihe': f'https://www.xiaoheihe.cn/app/bbs/link/{receipt}',
            'tieba': f'https://tieba.baidu.com/p/{receipt}'}[platform]


@asynccontextmanager
async def _browser_page(platform, cookie):
    from playwright.async_api import Error, async_playwright

    async with BROWSER_SLOT, async_playwright() as playwright:
        browser = None
        try:
            for options in ({}, {'channel': 'msedge'}, {'channel': 'chrome'}):
                try:
                    browser = await playwright.chromium.launch(headless=True, **options)
                    break
                except Error as exc:
                    message = str(exc).lower()
                    if "executable doesn't exist" not in message and 'not found' not in message:
                        raise
            if browser is None:
                raise RuntimeError('No installed headless browser')
            context = await browser.new_context(service_workers='block')
            cookies = []
            for part in cookie.split(';'):
                name, sep, value = part.strip().partition('=')
                if name and sep:
                    cookies.append({'name': name, 'value': value,
                                    'domain': '.' + DOMAINS[platform], 'path': '/', 'secure': True})
            await context.add_cookies(cookies)
            page = await context.new_page()
            page.set_default_timeout(12000)
            # Credentials stay in the cookie jar; external navigations never get
            # an editor click, even when an official page redirects unexpectedly.
            async def navigation_guard(route):
                request = route.request
                if request.is_navigation_request() and not _official(platform, request.url):
                    await route.abort()
                else:
                    await route.continue_()
            await context.route('**/*', navigation_guard)
            yield page
        finally:
            if browser is not None:
                await browser.close()


async def _page_risk(page, platform, guard, status=200):
    if not _official(platform, page.url):
        raise ValueError('Editor left official platform')
    # Inspect visible UI only: hidden login dialogs and script templates are common.
    text = await page.locator('body').inner_text()
    alert = detect_risk_signals(status, text, page.url)
    if alert:
        guard.trip(platform, alert.reason, alert.detail)
        return guard.get_state(platform)
    return None


async def _prepare(page, platform, title, content, target):
    if platform == 'bilibili':
        if title:
            await page.locator('input.bili-dyn-publishing__title__input').fill(title)
        await page.locator('.bili-rich-textarea__inner[contenteditable="true"]').fill(content)
        return page.locator('.bili-dyn-publishing__action.launcher')
    if platform == 'xiaoheihe':
        await page.locator('button.publish-btn').click()
        await page.locator('.editor-title__container [contenteditable="true"]').fill(title)
        await page.locator('.image-text__edit-content--inner [contenteditable="true"]').fill(content)
        return page.locator('button.editor-publish__btn.main-btn')
    trigger = page.locator('.button-wrapper--add-post')
    if await trigger.count():
        await trigger.click()
        panel = page.locator('.publisher-container')
        await panel.locator('.ql-editor[data-placeholder*="贴子标题"]').fill(title)
        await panel.locator('.ql-editor[data-placeholder*="正文"]').fill(content)
        disclosure = panel.locator('.t-radio-group-item:has-text("贴子含AI内容") label')
        if await disclosure.count():
            await disclosure.click()
        return panel.locator('.issue-btn')
    poster = page.locator('#tb_rich_poster_container')
    await poster.locator('input[name="title"]').fill(title)
    await poster.locator('#ueditor_replace[contenteditable="true"]').fill(content)
    return poster.locator('.poster_submit').first


async def publish_original(platform, content, title, target, *, accounts, guard, pacer):
    """Return a receipt, a retryable pre-submit error, or a non-retryable uncertainty."""
    submitted = False

    def failure(message, risk=None, **diag):
        result = {'ok': False, 'status': 'uncertain' if submitted else 'failed',
                  'retryable': not submitted, 'error': message}
        if risk:
            result['risk_alert'] = risk
        for k, v in diag.items():
            if v is not None and v != '':
                result[k] = v
        return result

    if platform not in DOMAINS:
        return failure('Unsupported original-post platform')
    if guard.is_tripped(platform):
        return failure('Platform requires owner attention', guard.get_state(platform))
    if not isinstance(content, str) or not content.strip() or not isinstance(title, str):
        return failure('Original post requires text content')
    title = title.strip()
    if platform in {'tieba', 'xiaoheihe'} and not title:
        return failure('Original post requires a title')
    if platform in {'bilibili', 'xiaoheihe'} and len(title) > {'bilibili': 20, 'xiaoheihe': 30}[platform]:
        return failure('Title exceeds editor limit')
    if platform == 'tieba' and (not isinstance(target, str) or not target.strip()
                               or len(target) > 100 or any(ord(c) < 32 for c in target)):
        return failure('Tieba requires a valid board name')
    stage = 'account_check'
    try:
        status = await accounts.check_platform(platform)
        if guard.is_tripped(platform):
            return failure('Platform requested verification', guard.get_state(platform), stage=stage)
        if not status.get('logged_in'):
            return failure('Account is not logged in', stage=stage)
        cookie = accounts.get_cookie_header(platform)
        if (not isinstance(cookie, str) or not cookie.isascii() or '=' not in cookie
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in cookie)):
            return failure('Missing or invalid session cookie', stage=stage)
        async with _browser_page(platform, cookie) as page:
            stage = 'goto_editor'
            url = START_URLS.get(platform) or 'https://tieba.baidu.com/f?kw=' + quote(target.strip(), safe='')
            response = await page.goto(url, wait_until='domcontentloaded', timeout=25000)
            await page.wait_for_timeout(1000)
            risk = await _page_risk(page, platform, guard, response.status if response else 200)
            if risk:
                return failure('Platform requested verification', risk, stage=stage, http_status=response.status if response else None)
            stage = 'prepare_editor'
            button = await _prepare(page, platform, title, content, target)
            risk = await _page_risk(page, platform, guard)
            if risk:
                return failure('Platform requested verification', risk, stage=stage)
            if (not await button.is_visible() or not await button.is_enabled()
                    or 'disabled' in (await button.get_attribute('class') or '').split()):
                return failure('Publish button is unavailable; review editor requirements', stage=stage)

            async def submit():
                nonlocal submitted, stage
                # Check again after waiting for the global outbound pacing slot.
                stage = 'pre_submit_risk_check'
                risk = await _page_risk(page, platform, guard)
                if risk:
                    return failure('Platform requested verification', risk, stage=stage)
                stage = 'wait_publish_response'
                async with page.expect_response(lambda r: _publication_response(platform, r), timeout=20000) as pending:
                    submitted = True
                    await button.click()
                response = await pending.value
                resp_status = response.status
                stage = 'parse_publish_response'
                payload = await response.json()
                message = ' '.join(str(payload.get(key) or '') for key in
                                   ('message', 'msg', 'error_msg', 'errmsg', 'error')) if isinstance(payload, dict) else ''
                alert = detect_risk_signals(resp_status, message, response.url)
                code = str(payload.get('code', '')) if isinstance(payload, dict) else ''
                verification = isinstance(payload, dict) and any(payload.get(key)
                    for key in ('captcha', 'need_captcha', 'need_vcode', 'vcode_md5'))
                if alert or verification or code in {'-352', '-412'} or re.search(r'captcha|verification', message, re.I):
                    guard.trip(platform, alert.reason if alert else 'verification_required',
                               alert.detail if alert else 'Platform requested verification')
                    return failure('Platform requested verification', guard.get_state(platform),
                                   stage=stage, http_status=resp_status, api_code=code[:20])
                receipt = _receipt(platform, payload) if 200 <= resp_status < 300 else ''
                if receipt:
                    return {'ok': True, 'status': 'published', 'retryable': False,
                            'receipt_id': receipt, 'receipt_url': _receipt_url(platform, receipt)}
                return failure('Submission has no confirmed post receipt; check the account before retrying',
                               stage=stage, http_status=resp_status, api_code=code[:20])

            return await pacer.send(submit)
    except Exception as exc:
        # Browser/network errors can contain cookies or editor text; record only sanitized metadata.
        return failure('Submission outcome is unknown; check the account before retrying' if submitted
                       else 'Official editor could not be prepared; retry after checking login and page availability',
                       stage=stage, error_type=type(exc).__name__)
