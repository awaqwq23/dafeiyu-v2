"""Search public GitHub repositories without credentials."""

import httpx


class GitHubSearchExtension:
    def __init__(self, *, enabled=True, api_url="https://api.github.com"):
        self.enabled = enabled
        self.api_url = api_url.rstrip("/")

    async def search(self, query, *, limit=5):
        if not self.enabled or not query.strip() or limit <= 0:
            return []
        limit = min(limit, 30)
        try:
            async with httpx.AsyncClient(timeout=8, headers={"Accept": "application/vnd.github+json",
                                                            "User-Agent": "dafeiyu-v2"}) as client:
                response = await client.get(self.api_url + "/search/repositories",
                                            params={"q": query, "per_page": limit})
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError):
            return []
        rows = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        return [{"name": row["full_name"], "stars": row.get("stargazers_count", 0),
                 "description": " ".join(str(row.get("description") or "").split())[:250],
                 "url": row["html_url"]}
                for row in rows[:limit] if isinstance(row, dict) and row.get("full_name") and row.get("html_url")]
