import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from sensors import original_publisher as original
from sensors.base import RiskControlGuard


class Locator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    @property
    def first(self):
        return self

    def locator(self, selector):
        return Locator(self.page, self.selector + ' ' + selector)

    async def fill(self, text):
        self.page.filled[self.selector] = text

    async def count(self):
        return 1

    async def is_visible(self):
        return True

    async def is_enabled(self):
        return True

    async def get_attribute(self, name):
        return ''

    async def click(self):
        if 'button-wrapper--add-post' in self.selector or '贴子含AI内容' in self.selector:
            return
        if 'publish-btn' in self.selector:
            self.page.url = 'https://www.xiaoheihe.cn/creator/editor/draft/image_text/local_1'
            return
        self.page.clicked += 1
        if self.page.click_error:
            raise RuntimeError('lost connection')

    async def inner_text(self):
        return self.page.body


class Page:
    def __init__(self, response=None):
        self.url = 'about:blank'
        self.response = response
        self.body = ''
        self.filled = {}
        self.clicked = 0
        self.click_error = False

    def locator(self, selector):
        return Locator(self, selector)

    def get_by_text(self, text, exact=False):
        return self.locator('text=' + text)

    async def goto(self, url, **kwargs):
        self.url = url
        return SimpleNamespace(status=200)

    async def wait_for_timeout(self, timeout):
        pass

    def expect_response(self, predicate, **kwargs):
        page = self

        class Pending:
            async def __aenter__(self):
                async def value():
                    if page.response is None:
                        raise TimeoutError()
                    assert predicate(page.response)
                    return page.response
                self.value = value()
                return self

            async def __aexit__(self, *args):
                if args[0]:
                    self.value.close()
        return Pending()


class Response:
    def __init__(self, platform, payload, status=200):
        self.url = {'bilibili': 'https://api.bilibili.com/x/dynamic/feed/create/dyn',
                    'xiaoheihe': 'https://api.xiaoheihe.cn/bbs/app/api/link/post',
                    'tieba': 'https://tieba.baidu.com/c/c/thread/add_pc'}[platform]
        self.request = SimpleNamespace(method='POST')
        self.status = status
        self.payload = payload

    async def json(self):
        return self.payload


@pytest.fixture
def setup(monkeypatch):
    page = Page()

    @asynccontextmanager
    async def browser_page(platform, cookie):
        yield page

    monkeypatch.setattr(original, '_browser_page', browser_page)

    async def check(platform):
        return {'logged_in': True, 'online': True}

    accounts = SimpleNamespace(check_platform=check, get_cookie_header=lambda _: 'session=ok')

    class Pacer:
        async def send(self, fn, *args, **kwargs):
            return await fn(*args, **kwargs)

    guard = RiskControlGuard()
    def run(platform='bilibili', **kwargs):
        return asyncio.run(original.publish_original(platform, 'body', 'title',
            '测试' if platform == 'tieba' else '', accounts=accounts, guard=guard,
            pacer=Pacer(), **kwargs))
    return page, accounts, guard, run


@pytest.mark.parametrize('platform,payload,receipt', [
    ('bilibili', {'code': 0, 'data': {'dyn_id': '123'}}, '123'),
    ('xiaoheihe', {'status': 'ok', 'result': {'link_id': '456'}}, '456'),
    ('tieba', {'error_code': '0', 'thread_id': '789'}, '789'),
])
def test_original_post_has_receipt(setup, platform, payload, receipt):
    page, _, _, run = setup
    page.response = Response(platform, payload)
    result = run(platform)
    assert result['ok'] and result['receipt_id'] == receipt
    assert page.clicked == 1
    assert 'body' in page.filled.values()


@pytest.mark.parametrize('payload', [{'code': 0}, {'code': -1, 'message': 'rejected'}])
def test_no_receipt_never_reports_success_or_retries(setup, payload):
    page, _, _, run = setup
    page.response = Response('bilibili', payload)
    result = run()
    assert result['status'] == 'uncertain' and not result['retryable']


def test_click_failure_is_uncertain(setup):
    page, _, _, run = setup
    page.click_error = True
    result = run()
    assert result['status'] == 'uncertain' and page.clicked == 1


def test_challenge_before_click_stops_and_trips_guard(setup):
    page, _, guard, run = setup
    page.body = '请完成安全验证'
    result = run()
    assert not result['ok'] and result['risk_alert']
    assert guard.is_tripped('bilibili') and page.clicked == 0


def test_challenge_response_stops_and_is_uncertain(setup):
    page, _, guard, run = setup
    page.response = Response('bilibili', {'code': -352, 'message': 'captcha required'})
    result = run()
    assert result['status'] == 'uncertain' and result['risk_alert']
    assert guard.is_tripped('bilibili')


def test_logged_out_account_does_not_open_editor(setup):
    page, accounts, _, run = setup
    async def logged_out(platform):
        return {'logged_in': False}
    accounts.check_platform = logged_out
    result = run()
    assert result['retryable'] and page.url == 'about:blank'


def test_prepare_error_is_retryable(setup, monkeypatch):
    _, _, _, run = setup
    async def prepare(*args):
        raise RuntimeError('missing editor')
    monkeypatch.setattr(original, '_prepare', prepare)
    result = run()
    assert result['status'] == 'failed' and result['retryable']


@pytest.mark.parametrize('url', ['https://evil.example/x/dynamic/feed/create/dyn',
    'https://bilibili.com.evil.example/x/dynamic/feed/create/dyn'])
def test_foreign_publication_response_rejected(url):
    response = Response('bilibili', {'code': 0, 'data': {'dyn_id': '12'}})
    response.url = url
    assert not original._publication_response('bilibili', response)


def test_xiaoheihe_current_editor_top_level_receipt():
    assert original._receipt('xiaoheihe', {'status': 'ok', 'link_id': '987'}) == '987'


@pytest.mark.parametrize('body', ['draft=1&title=a', '{"draft":true}', 'edit=1'])
def test_xiaoheihe_draft_and_edit_responses_are_excluded(body):
    response = Response('xiaoheihe', {'status': 'ok', 'link_id': '987'})
    response.request.post_data = body
    assert not original._publication_response('xiaoheihe', response)


@pytest.mark.parametrize('receipt', ['', '0', '-1', 'https://evil.example/1', True])
def test_invalid_receipt_is_not_success(receipt):
    assert original._receipt('bilibili', {'code': 0, 'data': {'dyn_id': receipt}}) == ''


def test_guard_open_prevents_browser_work(setup):
    page, _, guard, run = setup
    guard.trip('bilibili', 'verification', 'Owner must verify')
    assert run()['risk_alert'] and page.url == 'about:blank'


def test_verification_flag_overrides_receipt(setup):
    page, _, guard, run = setup
    page.response = Response('bilibili', {'code': 0, 'need_vcode': 1, 'data': {'dyn_id': '12'}})
    result = run()
    assert result['status'] == 'uncertain' and guard.is_tripped('bilibili')
