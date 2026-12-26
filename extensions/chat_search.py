"""Public search with local, current-clause-only intent extraction."""

import re
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from .github_search import GitHubSearchExtension


PRIVATE_QUERY = re.compile(
    r'[我你他她咱](?:的|们|家|住|叫|是|上次|之前)|账号|密码|密钥|手机号|身份证|聊天|住址|病历|同学|同事|朋友|'
    r'\d{5,}|[\w.+-]+@[\w.-]+|https?://|\b(?:my|your|our|password|token|secret)\b', re.I)
SEARCH_INTENT = re.compile(r'(?:你)?(?:能|可以)?(?:帮我|帮忙|给我|麻烦你|请你|请)?(?:联网|上网|去)?'
                           r'(?:搜索|搜一下|搜一搜|搜|查一下|查找|找一下|推荐)(?:一下)?\s*(.*)', re.I)


def extract_search_query(content: str) -> str | None:
    # shortcut: ambiguous/private clauses are skipped; ask for public keywords in chat.
    for clause in re.split(r'[，,。！？!?；;\n]+', content):
        clause = clause.strip()
        if re.search(r'不要|别搜|别查|不需要|不用|别推荐|记得|上次|以前|刚才', clause):
            continue
        match = SEARCH_INTENT.fullmatch(clause)
        if match:
            query = match[1]
        else:
            # Bare “什么玩意/什么意思” asks about the conversation, not the public web.
            match = re.fullmatch(r'(最近|现在|目前)?(?:有|有没有)?什么(.+?)(?:(?:值得|可以)?推荐)?(?:吗|呢)?', clause)
            if match:
                if not re.search(r'推荐|好玩|好看|好用|值得|适合|攻略|教程|新闻|新游|开源|免费', clause):
                    continue
                query = ' '.join(part for part in match.groups() if part)
            elif re.search(r'官网.*(?:哪|什么)|(?:天气|下雨|气温).*吗|最新版.*(?:多少|什么)|什么时候.*(?:开始|结束|发布|发售)', clause):
                query = clause
            else:
                continue
        query = re.sub(r'^(?:几[个款本部种]|一些|点|个)\s*', '', query).strip(' ：:？?')
        query = re.sub(r'[吗呢]$', '', query) if match and SEARCH_INTENT.fullmatch(clause) else query
        if query and len(query) <= 160 and not PRIVATE_QUERY.search(query):
            return query
    return None


def _public_link(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {'https', 'http'} and parsed.hostname and not parsed.username and not parsed.password
    except ValueError:
        return False


SEARCH_HEADERS = {
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'),
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
}


def _relevant(query, row):
    text = f"{row.get('name', '')} {row.get('description', '')} {row.get('url', '')}".casefold()
    words = [word for word in re.findall(r'[a-z]{3,}', query.casefold())
             if word not in {'github', 'official', 'the', 'for'}]
    if words and not all(word in text or (word == 'tutorial' and 'course' in text) for word in words):
        return False
    topic = re.sub(
        r'注意事项|好玩的|有什么|推荐|官网|在哪|最新版|是多少|什么时候|开始|结束|明天|今天|后天|'
        r'怎么|如何|哪些|攻略|一下|请问|会|吗|呢|的',
        '', query,
    )
    chunks = re.findall(r'[\u3400-\u9fff]{2,}', topic)
    pairs = {chunk[index:index + 2] for chunk in chunks for index in range(len(chunk) - 1)}
    return (sum(pair in text for pair in pairs) >= max(1, (len(pairs) + 1) // 2)) if pairs else bool(words)


def _extract_links(query, rows):
    links = []
    seen = set()
    for row in rows:
        url = row.get('url', '')
        title = ' '.join(str(row.get('name', '')).split())[:180]
        official = True
        if '官网' in query:
            # shortcut: exact product/domain name evidence only; ambiguous ownership gets a search page.
            names = re.findall(r'[a-z][a-z0-9-]+', query.casefold())
            host = (urlsplit(url).hostname or '').casefold() if _public_link(url) else ''
            labels = host.split('.')
            official = bool(names and len(labels) >= 2 and labels[-2] in names)
        if title and _public_link(url) and official and url not in seen and _relevant(query, row):
            description = BeautifulSoup(str(row.get('description', '')), 'html.parser').get_text(' ', strip=True)
            description = ' '.join(description.split())[:220]
            links.append(f'{title}\n' + (f'搜索摘要：{description}\n' if description else '') + url)
            seen.add(url)
        if len(links) == 3:
            break
    return links


class ChatSearchExtension:
    async def search(self, query: str) -> str:
        if not query.strip() or len(query) > 160 or PRIVATE_QUERY.search(query):
            return '请给我几个公开的搜索关键词，我再去查。'
        rows = []
        keywords = re.sub(r'好玩的|有什么|在哪|是多少|什么时候|吗$|呢$', '', query).strip()
        keywords = re.sub(r'会?下雨', '天气预报', keywords)
        if re.search(r'github|开源', query, re.I):
            rows = await GitHubSearchExtension().search(re.sub(r'github', '', query, flags=re.I).strip(), limit=3)
        links = _extract_links(query, rows) if rows else []
        if not links:
            bing_rows = []
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=True, headers=SEARCH_HEADERS) as client:
                    response = await client.get('https://cn.bing.com/search', params={'q': keywords})
                    response.raise_for_status()
                soup = BeautifulSoup(response.text, 'html.parser')
                for item in soup.select('li.b_algo'):
                    link = item.select_one('h2 a[href]')
                    snippet = item.select_one('.b_caption p')
                    if link:
                        bing_rows.append({'name': link.get_text(' ', strip=True), 'url': link['href'],
                                          'description': snippet.get_text(' ', strip=True) if snippet else ''})
            except (httpx.HTTPError, ValueError):
                pass
            links = _extract_links(query, bing_rows) if bing_rows else []
        if not links:
            rss_rows = []
            try:
                rss_params = {'q': keywords, 'format': 'rss'}
                if re.search(r'[\u3400-\u9fff]', keywords):
                    rss_params.update({'mkt': 'zh-CN', 'setlang': 'zh-Hans'})
                async with httpx.AsyncClient(timeout=8, follow_redirects=True, headers=SEARCH_HEADERS) as client:
                    response = await client.get('https://www.bing.com/search', params=rss_params)
                    response.raise_for_status()
                root = ElementTree.fromstring(response.text)
                rss_rows = [{'name': item.findtext('title', ''), 'url': item.findtext('link', ''),
                             'description': item.findtext('description', '')}
                            for item in root.findall('./channel/item')]
            except (httpx.HTTPError, ElementTree.ParseError, ValueError):
                pass
            links = _extract_links(query, rss_rows) if rss_rows else []
        if not links and re.search(r'[\u3400-\u9fff]', keywords):
            so_rows = []
            try:
                async with httpx.AsyncClient(timeout=8, follow_redirects=True, headers=SEARCH_HEADERS) as client:
                    response = await client.get('https://www.so.com/s', params={'q': keywords})
                    response.raise_for_status()
                soup = BeautifulSoup(response.text, 'html.parser')
                for item in soup.select('li.res-list'):
                    link = item.select_one('h3 a')
                    snippet = item.select_one('.res-desc, p')
                    if link:
                        href = link.get('data-mdurl') or link.get('href') or ''
                        so_rows.append({'name': link.get_text(' ', strip=True), 'url': href,
                                        'description': snippet.get_text(' ', strip=True) if snippet else ''})
            except (httpx.HTTPError, ValueError):
                pass
            links = _extract_links(query, so_rows) if so_rows else []
        return ('搜到这些公开结果，点链接可以看原文：\n\n' + '\n\n'.join(links)
                if links else '这次联网未查到可用结果。下面只是浏览器搜索页，可点开重试：\n'
                + 'https://cn.bing.com/search?' + urlencode({'q': query}))
