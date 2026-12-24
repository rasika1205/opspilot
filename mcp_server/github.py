"""A small GitHub client with timeouts, retries and an idempotent "create issue"."""

import asyncio
import os
import random
import re

import httpx

TIMEOUT = httpx.Timeout(15, connect=10)
MAX_ATTEMPTS = 4
MAX_WAIT = 30.0
TLS = httpx.create_ssl_context()  # slow to make, so all requests share it

MARKER = re.compile(r"<!--\s*opspilot:key=([A-Za-z0-9_-]+)\s*-->")
KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")
NEWEST_ISSUES = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $after, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { number body url }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


class GitHubError(Exception):
    """A GitHub request failed. The message is safe to show and has no secrets."""


def marker(key: str) -> str:
    """The hidden comment that ties a GitHub issue to one OpsPilot action."""
    return f"<!-- opspilot:key={key} -->"


def is_ours(body: str | None) -> bool:
    return bool(MARKER.search(body or ""))


class GitHubClient:
    def __init__(
        self, token: str, repo: str, api_url: str = "https://api.github.com", base_delay: float = 0.5
    ):
        self.repo = repo
        self.repo_path = f"/repos/{repo}"
        self._api_url = api_url
        self._base_delay = base_delay
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @classmethod
    def from_env(cls) -> "GitHubClient":
        token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
        if not token or not repo:
            raise GitHubError("Set GITHUB_TOKEN and GITHUB_REPO in .env.")
        return cls(
            token,
            repo,
            os.environ.get("GITHUB_API_URL", "https://api.github.com"),
            float(os.environ.get("GITHUB_RETRY_DELAY", "0.5")),
        )

    # ---- requests ----------------------------------------------------------

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self._api_url, headers=self._headers, timeout=TIMEOUT, verify=TLS)

    async def _wait(self, attempt: int, response: httpx.Response | None = None) -> None:
        """Exponential backoff with jitter, unless GitHub says how long to wait."""
        asked = (response.headers.get("retry-after") or "") if response is not None else ""
        delay = float(asked) if asked.isdigit() else self._base_delay * 2**attempt * random.uniform(0.8, 1.2)
        if delay > MAX_WAIT:
            raise GitHubError(f"GitHub asked to wait {delay:.0f} seconds. Try again later.")
        await asyncio.sleep(delay)

    @staticmethod
    def _is_temporary(response: httpx.Response) -> bool:
        if response.status_code == 429 or response.status_code >= 500:
            return True
        return response.status_code == 403 and "retry-after" in response.headers

    @staticmethod
    def _check(response: httpx.Response) -> httpx.Response:
        if response.is_success or response.status_code == 404:
            return response
        if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
            raise GitHubError("The GitHub rate limit is used up. Try again later.")
        hints = {401: "the token is wrong or expired", 403: "the token does not have permission for this"}
        hint = hints.get(response.status_code) or "the request was refused"
        raise GitHubError(f"GitHub answered {response.status_code}: {hint}.")

    async def _get(self, http: httpx.AsyncClient, path: str, **kwargs) -> httpx.Response:
        return await self._read(http, "GET", path, **kwargs)

    async def _read(self, http: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
        """Reading is safe to repeat, so it is retried on timeouts and temporary errors."""
        for attempt in range(MAX_ATTEMPTS):
            last = attempt == MAX_ATTEMPTS - 1
            try:
                response = await http.request(method, path, **kwargs)
            except httpx.TransportError as error:
                if last:
                    raise GitHubError(f"GitHub could not be reached ({type(error).__name__}).") from error
                await self._wait(attempt)
                continue
            if last or not self._is_temporary(response):
                return self._check(response)
            await self._wait(attempt, response)
        raise AssertionError("unreachable")

    async def _pages(self, http: httpx.AsyncClient, path: str, params: dict, max_pages: int):
        """Yield the items of a list endpoint, page by page."""
        for page in range(1, max_pages + 1):
            response = await self._get(http, path, params={**params, "per_page": 100, "page": page})
            if response.status_code == 404:
                raise GitHubError(f"{self.repo} was not found, or the token cannot see it.")
            items = response.json()
            for item in items:
                yield item
            if len(items) < 100:
                return

    # ---- reading -------------------------------------------------------------

    async def open_issues(self, limit: int) -> list[dict]:
        """Open issues, oldest first. GitHub mixes pull requests into this list, so skip them."""
        found: list[dict] = []
        params = {"state": "open", "sort": "created", "direction": "asc"}
        async with self._http() as http:
            async for item in self._pages(http, f"{self.repo_path}/issues", params, max_pages=10):
                if "pull_request" in item:
                    continue
                found.append(item)
                if len(found) == limit:
                    break
        return found

    async def open_pull_requests(self, limit: int) -> list[dict]:
        found: list[dict] = []
        async with self._http() as http:
            async for item in self._pages(http, f"{self.repo_path}/pulls", {"state": "open"}, max_pages=5):
                found.append(item)
                if len(found) == limit:
                    break
        return found

    async def pull_request(self, number: int) -> tuple[dict, list[dict]] | None:
        async with self._http() as http:
            response = await self._get(http, f"{self.repo_path}/pulls/{number}")
            if response.status_code == 404:
                return None
            files = [
                f async for f in self._pages(http, f"{self.repo_path}/pulls/{number}/files", {}, max_pages=3)
            ]
        return response.json(), files

    async def search(self, query: str, kind: str, limit: int) -> list[dict]:
        # The token may see other repositories. Drop scope words from the query,
        # so that text inside an issue cannot steer a search outside this one.
        words = re.sub(r"(?i)-?\b(repo|org|user|owner|enterprise):\S*", " ", query).split()
        if not words:
            return []
        params = {"q": f"{' '.join(words)[:200]} repo:{self.repo}", "per_page": limit}
        async with self._http() as http:
            response = await self._get(http, f"/search/{kind}", params=params)
        if response.status_code == 404:
            return []
        return response.json().get("items", [])

    async def contributing(self) -> str | None:
        async with self._http() as http:
            response = await self._get(
                http,
                f"{self.repo_path}/contents/CONTRIBUTING.md",
                headers={"Accept": "application/vnd.github.raw+json"},
            )
        return None if response.status_code == 404 else response.text

    async def metadata(self) -> dict:
        async with self._http() as http:
            response = await self._get(http, self.repo_path)
        if response.status_code == 404:
            raise GitHubError(f"{self.repo} was not found, or the token cannot see it.")
        return response.json()

    # ---- writing ---------------------------------------------------------------

    async def find_by_key(self, key: str) -> dict | None:
        """Find the issue an earlier attempt created, open or closed.

        This asks GitHub's GraphQL API. The normal issue list and the search only show
        a new issue after some seconds (measured: about 7), and a second attempt that
        comes sooner would create a duplicate. It looks at the newest 500.
        """
        owner, name = self.repo.split("/", 1)
        after = None
        async with self._http() as http:
            for _ in range(5):
                asked = {"query": NEWEST_ISSUES, "variables": {"owner": owner, "name": name, "after": after}}
                answer = (await self._read(http, "POST", "/graphql", json=asked)).json()
                repository = (answer.get("data") or {}).get("repository")
                if answer.get("errors") or not repository:
                    # Without a sure answer, nothing may be created.
                    raise GitHubError(f"GitHub could not say whether {self.repo} already has this issue.")
                for issue in repository["issues"]["nodes"]:
                    if key in MARKER.findall(issue["body"] or ""):
                        return {"number": issue["number"], "html_url": issue["url"]}
                page = repository["issues"]["pageInfo"]
                if not page["hasNextPage"]:
                    break
                after = page["endCursor"]
        return None

    async def create_issue(self, title: str, body: str, labels: list[str], key: str) -> tuple[dict, bool]:
        """Create an issue once per key. Returns the issue and whether it is new.

        A failed POST is never simply repeated: GitHub may have created the issue
        and only the answer got lost. So every attempt first looks for the key.
        """
        payload = {"title": title, "body": f"{body}\n\n{marker(key)}", "labels": labels}
        problem = ""
        for attempt in range(MAX_ATTEMPTS):
            existing = await self.find_by_key(key)
            if existing:
                return existing, False
            response = None
            try:
                async with self._http() as http:
                    response = await http.post(f"{self.repo_path}/issues", json=payload)
            except httpx.TransportError as error:
                problem = f"GitHub could not be reached ({type(error).__name__})."
            else:
                if response.status_code == 201:
                    return response.json(), True
                if not self._is_temporary(response):
                    self._check(response)
                    raise GitHubError(f"GitHub answered {response.status_code}: the issue was not created.")
                problem = f"GitHub answered {response.status_code}."
            await self._wait(attempt, response)
        existing = await self.find_by_key(key)
        if existing:
            return existing, False
        raise GitHubError(f"The issue was not created after {MAX_ATTEMPTS} attempts. {problem}")
