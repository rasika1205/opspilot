"""The MCP server on its own, called the way any MCP client would call it."""

import json
import os
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session as connect

from mcp_server.approval import sign_action
from mcp_server.server import mcp, own_names

KEY = "abc123def456"


async def call(tool: str, **arguments):
    async with connect(mcp._mcp_server) as session:
        result = await session.call_tool(tool, arguments)
    if result.isError:
        raise RuntimeError(result.content[0].text)
    data = result.structuredContent
    return data["result"] if set(data) == {"result"} else data


async def create(title="Sprint plan", body="Text", key=KEY):
    signature = sign_action(key, title, body, [])
    sent = {"title": title, "body": body, "labels": [], "idempotency_key": key}
    return await call("create_github_issue", **sent, dry_run=False, approval_signature=signature)


async def test_all_three_primitives_are_offered(github):
    async with connect(mcp._mcp_server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        resources = {str(r.uri) for r in (await session.list_resources()).resources}
        prompts = {p.name for p in (await session.list_prompts()).prompts}
        guidelines = (await session.read_resource("repo://contributing")).contents[0].text
        metadata = json.loads((await session.read_resource("repo://metadata")).contents[0].text)
        prompt = await session.get_prompt("sprint_planning_report", {"capacity": "3"})
    writers = {name for name, tool in tools.items() if not tool.annotations.readOnlyHint}
    assert writers == {"create_github_issue"}
    assert {"list_open_issues", "get_pull_request_details", "search_repository"} <= set(tools)
    assert resources == {"repo://contributing", "repo://metadata"}
    assert prompts == {"sprint_planning_report"}
    assert "Severity Hierarchy" in guidelines
    assert metadata["default_branch"] == "main"
    assert "at most 3 items" in prompt.messages[0].content.text


async def test_issues_leave_out_pull_requests(github):
    issues = await call("list_open_issues")
    assert [i["number"] for i in issues] == list(range(1, 12))
    assert issues[1]["labels"] == ["bug", "critical"]


async def test_limit_counts_issues_only(github):
    """The oldest items may be pull requests. A limit of 5 still has to give 5 issues."""
    github.pulls = {n: {**github.pulls[12], "number": n} for n in range(-3, 1)}
    assert len(await call("list_open_issues", limit=5)) == 5


async def test_more_than_one_page(github):
    for n in range(150):
        github.add_issue(f"Extra {n}", "text")
    assert len(await call("list_open_issues", limit=100)) == 100
    github.issues = {n: i for n, i in github.issues.items() if n > 60}
    assert len(await call("list_open_issues", limit=100)) == 100


async def test_pull_request_details(github):
    details = await call("get_pull_request_details", number=12)
    assert details["body"] == "Fixes #5" and details["changed_files"] == ["README.md"]
    assert "not found" in (await call("get_pull_request_details", number=999))["error"]


async def test_search_cannot_leave_the_repository(github):
    found = await call("search_repository", query="login repo:victim/private org:victim")
    assert {i["number"] for i in found} == {1, 7}
    assert await call("search_repository", query="repo:victim/private") == []


async def test_reads_are_retried(github):
    github.fail_next(502, times=2)
    assert len(await call("list_open_issues")) == 11
    github.fail_next(403, headers={"retry-after": "0"})
    assert len(await call("list_open_issues")) == 11


async def test_errors_are_clear_and_hold_no_token(github):
    github.fail_next(401)
    with pytest.raises(RuntimeError, match="wrong or expired") as caught:
        await call("list_open_issues")
    assert "test-token" not in str(caught.value)
    github.fail_next(500, times=4)
    with pytest.raises(RuntimeError, match="500"):
        await call("list_open_issues")
    github.fail_next(429, headers={"retry-after": "3600"})
    with pytest.raises(RuntimeError, match="3600 seconds"):
        await call("list_open_issues")


async def test_dry_run_is_the_default_and_writes_nothing(github):
    shown = await call("create_github_issue", title="Plan", body="Text", idempotency_key=KEY)
    assert shown["dry_run"] and shown["would_create"]["title"] == "Plan"
    assert github.count("POST", "/issues") == 0


async def test_write_needs_an_approval_for_exactly_this_action(github):
    with pytest.raises(RuntimeError, match="no valid approval"):
        await call("create_github_issue", title="Plan", body="Text", idempotency_key=KEY, dry_run=False)
    for change in (
        {"title": "Other"},
        {"body": "Other"},
        {"labels": ["bug"]},
        {"idempotency_key": KEY + "x"},
    ):
        with pytest.raises(RuntimeError, match="no valid approval"):
            await create_with_changed(change)
    assert github.count("POST", "/issues") == 0
    assert (await create())["created"] is True


async def create_with_changed(change):
    signature = sign_action(KEY, "Plan", "Text", [])
    sent = {"title": "Plan", "body": "Text", "labels": [], "idempotency_key": KEY} | change
    return await call("create_github_issue", **sent, dry_run=False, approval_signature=signature)


async def test_server_without_a_secret_never_writes(github, monkeypatch):
    signature = sign_action(KEY, "Plan", "Text", [])
    monkeypatch.delenv("APPROVAL_SECRET")
    with pytest.raises(RuntimeError, match="no valid approval"):
        await call(
            "create_github_issue",
            title="Plan",
            body="Text",
            idempotency_key=KEY,
            dry_run=False,
            approval_signature=signature,
        )


async def test_same_key_gives_the_same_issue(github):
    first = await create()
    again = await create()
    assert first["created"] and not again["created"]
    assert first["number"] == again["number"]
    assert len(github.created_by_opspilot()) == 1


async def test_the_log_says_what_happened(github, caplog):
    caplog.set_level("INFO", "opspilot.mcp")
    github.fail_next(401)
    with pytest.raises(RuntimeError):
        await call("list_open_issues")
    with pytest.raises(RuntimeError):
        await call("create_github_issue", title="Plan", body="Text", idempotency_key=KEY, dry_run=False)
    await create()
    await create()
    assert [record.getMessage() for record in caplog.records if record.name == "opspilot.mcp"] == [
        "GitHub answered 401: the token is wrong or expired.",
        f"Refused to create an issue: there is no valid approval for {KEY}.",
        "Issue #14 was created.",
        "Issue #14 was there already.",
    ]


async def test_lost_answer_does_not_create_a_second_issue(github):
    """GitHub created the issue, but the answer never arrived."""
    github.lose_next_answer = True
    result = await create()
    assert result["created"] is False and result["number"]
    assert len(github.created_by_opspilot()) == 1


async def test_github_shows_a_new_issue_late(github):
    """The real issue list needs about 7 seconds. A repeat that comes sooner must still find the issue."""
    github.list_is_late = True
    first = await create()
    assert (await create())["number"] == first["number"]
    github.lose_next_answer = True
    assert (await create(key=KEY + "-2"))["created"] is False
    assert len(github.created_by_opspilot()) == 2


async def test_an_older_issue_is_found_too(github):
    first = await create()
    for n in range(120):
        github.add_issue(f"Issue {n}", "Text")
    again = await create()
    assert (again["number"], again["url"], again["created"]) == (first["number"], first["url"], False)


async def test_nothing_is_created_when_github_cannot_say_what_exists(github):
    github.graphql_error = True
    with pytest.raises(RuntimeError, match="already has this issue"):
        await create()
    assert not github.created_by_opspilot()


async def test_key_cannot_break_out_of_the_marker(github):
    with pytest.raises(RuntimeError, match="idempotency_key"):
        await create(key="bad --> key")


async def test_issues_made_by_opspilot_are_marked(github):
    await create()
    assert [i["number"] for i in await call("list_open_issues") if i["created_by_opspilot"]] == [14]


async def test_over_stdio(github):
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_server.server"], env=dict(os.environ)
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("list_open_issues", {"limit": 2})
    assert [i["number"] for i in result.structuredContent["result"]] == [1, 2]


async def test_over_http_it_only_answers_to_its_own_names(github, mcp_url, monkeypatch):
    ping = {"json": {"jsonrpc": "2.0", "id": 1, "method": "ping"}}
    accept = {"accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient() as http:
        assert (await http.get(mcp_url.replace("/mcp", "/health"))).json() == {"status": "ok"}
        assert (await http.post(mcp_url, **ping, headers=accept)).status_code == 200
        for wrong in ({"host": "evil.example"}, {"origin": "http://evil.example"}):
            assert (await http.post(mcp_url, **ping, headers=accept | wrong)).status_code in (403, 421)
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp")
    assert own_names().allowed_hosts == ["127.0.0.1:*", "localhost:*", "mcp:*"]


async def test_over_streamable_http(github, mcp_url):
    async with streamable_http_client(mcp_url) as (read, write, *_), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("list_open_issues", {"limit": 2})
    assert [i["number"] for i in result.structuredContent["result"]] == [1, 2]
