"""A small stand-in for api.github.com, so tests never touch a real repository.

It can fail on purpose: see `fail_next` and `lose_next_answer`.
"""

import json
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

REPO = "example/sandbox"
DATA = Path(__file__).parent / "data" / "sandbox.json"


class FakeGitHub:
    def __init__(self) -> None:
        data = json.loads(DATA.read_text(encoding="utf-8"))
        self.contributing: str = data["contributing"]
        self.pulls = {p["number"]: p for p in data["pull_requests"]}
        self.issues = {i["number"]: {**i, "state": "open"} for i in data["issues"]}
        self.requests: list[tuple[str, str]] = []
        self.failures: list[tuple[int, dict]] = []
        self.lose_next_answer = False
        self.graphql_error = False
        self.list_is_late = False  # like the real one: a new issue is missing in the list for some seconds
        self.after_create: Callable[[], None] | None = None
        self.url = ""

    # ---- what tests use -----------------------------------------------------

    def fail_next(self, status: int, times: int = 1, headers: dict | None = None) -> None:
        self.failures += [(status, headers or {})] * times

    def add_issue(self, title: str, body: str, labels: list[str] | None = None) -> int:
        number = max([*self.issues, *self.pulls]) + 1
        self.issues[number] = {
            "number": number,
            "title": title,
            "body": body,
            "labels": labels or [],
            "created_at": f"2026-12-23T00:00:{number % 60:02d}Z",
            "state": "open",
        }
        return number

    def created_by_opspilot(self) -> list[dict]:
        return [i for i in self.issues.values() if "opspilot:key=" in (i["body"] or "")]

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p in self.requests if m == method and p.endswith(path))

    # ---- the API --------------------------------------------------------------

    def _issue(self, item: dict, pull: bool = False) -> dict:
        shown = {
            "number": item["number"],
            "title": item["title"],
            "body": item["body"],
            "state": item.get("state", "open"),
            "labels": [{"name": name} for name in item.get("labels", [])],
            "created_at": item["created_at"],
            "html_url": f"https://github.example/{REPO}/issues/{item['number']}",
            "user": {"login": "someone"},
        }
        return {**shown, "pull_request": {}} if pull else shown

    @staticmethod
    def _page(request: Request, items: list) -> JSONResponse:
        size, page = int(request.query_params.get("per_page", 30)), int(request.query_params.get("page", 1))
        return JSONResponse(items[(page - 1) * size : page * size])

    async def list_issues(self, request: Request) -> Response:
        both = [self._issue(i) for i in self.issues.values()]
        if self.list_is_late:
            both = [i for i in both if "opspilot:key=" not in (i["body"] or "")]
        both += [self._issue(p, pull=True) for p in self.pulls.values()]
        if request.query_params.get("state", "open") == "open":
            both = [i for i in both if i["state"] == "open"]
        newest_first = request.query_params.get("direction", "desc") == "desc"
        return self._page(request, sorted(both, key=lambda i: i["number"], reverse=newest_first))

    async def graphql(self, request: Request) -> Response:
        """Only the question that find_by_key asks."""
        sent = await request.json()
        asked = sent["variables"]
        assert "CREATED_AT, direction: DESC" in sent["query"]
        if self.graphql_error or f"{asked['owner']}/{asked['name']}" != REPO:
            return JSONResponse({"data": {"repository": None}, "errors": [{"message": "Failed on purpose"}]})
        newest = [self._issue(self.issues[n]) for n in sorted(self.issues, reverse=True)]
        start = int(asked["after"] or 0)
        nodes = [{"number": i["number"], "body": i["body"], "url": i["html_url"]} for i in newest]
        page = {"hasNextPage": len(nodes) > start + 100, "endCursor": str(start + 100)}
        issues = {"nodes": nodes[start : start + 100], "pageInfo": page}
        return JSONResponse({"data": {"repository": {"issues": issues}}})

    async def create_issue(self, request: Request) -> Response:
        sent = await request.json()
        number = self.add_issue(sent["title"], sent["body"], sent.get("labels"))
        if self.after_create:
            self.after_create()
        if self.lose_next_answer:
            self.lose_next_answer = False
            return JSONResponse({"message": "Bad gateway"}, 502)
        return JSONResponse(self._issue(self.issues[number]), 201)

    async def list_pulls(self, request: Request) -> Response:
        return self._page(request, [{**self._issue(p), "draft": False} for p in self.pulls.values()])

    async def get_pull(self, request: Request) -> Response:
        pull = self.pulls.get(int(request.path_params["number"]))
        return JSONResponse(self._issue(pull)) if pull else JSONResponse({"message": "Not Found"}, 404)

    async def pull_files(self, request: Request) -> Response:
        pull = self.pulls[int(request.path_params["number"])]
        return self._page(request, [{"filename": name} for name in pull["files"]])

    async def search_issues(self, request: Request) -> Response:
        query = request.query_params["q"]
        assert re.findall(r"repo:(\S+)", query) == [REPO], query
        words = [w.lower() for w in query.split() if ":" not in w]
        found = [i for i in self.issues.values() if any(w in i["title"].lower() for w in words)]
        return JSONResponse(
            {"items": [self._issue(i) for i in found[: int(request.query_params["per_page"])]]}
        )

    async def contents(self, request: Request) -> Response:
        return PlainTextResponse(self.contributing)

    async def repo(self, request: Request) -> Response:
        return JSONResponse(
            {
                "full_name": REPO,
                "description": None,
                "language": None,
                "default_branch": "main",
                "open_issues_count": len(self.issues) + len(self.pulls),
            }
        )

    def app(self) -> Starlette:
        base = f"/repos/{REPO}"
        routes = [
            Route(base, self.repo),
            Route(f"{base}/issues", self.list_issues),
            Route(f"{base}/issues", self.create_issue, methods=["POST"]),
            Route(f"{base}/pulls", self.list_pulls),
            Route(f"{base}/pulls/{{number:int}}", self.get_pull),
            Route(f"{base}/pulls/{{number:int}}/files", self.pull_files),
            Route(f"{base}/contents/CONTRIBUTING.md", self.contents),
            Route("/search/issues", self.search_issues),
            Route("/graphql", self.graphql, methods=["POST"]),
        ]

        async def fail_on_purpose(request: Request, call_next):
            self.requests.append((request.method, request.url.path))
            if self.failures:
                status, headers = self.failures.pop(0)
                return JSONResponse({"message": "Failed on purpose"}, status, headers)
            return await call_next(request)

        return Starlette(routes=routes, middleware=[Middleware(BaseHTTPMiddleware, dispatch=fail_on_purpose)])


@contextmanager
def running(app, port: int = 0):
    """Serve an ASGI app from a background thread and give its address."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the test server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
