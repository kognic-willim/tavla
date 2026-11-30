import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta

import pytest

from tavla import board as core

REAL_GRAPHQL = core.graphql  # the autouse fixture swaps in a fake

NOW = datetime.now(UTC).isoformat()
JOBS = {
    "aaaa1111": {"name": "fix flaky deploy", "state": "blocked", "intent": "https://github.com/acme/infra/issues/7 look", "updatedAt": NOW, "cwd": "/Users/me/Code/my repo"},
    "bbbb2222": {"name": "chart bump", "state": "working", "intent": "bump it", "children": [{"kind": "pr", "href": "https://github.com/acme/charts/pull/40"}], "updatedAt": NOW},
    "cccc3333": {"name": "random question", "state": "done", "intent": "what is x", "output": {"result": "x is y"}, "updatedAt": NOW},
}


def item(repo, number, title, status, sprint=None, priority=None):
    content = {"__typename": "Issue", "number": number, "title": title, "url": f"https://github.com/{repo}/issues/{number}", "repository": {"nameWithOwner": repo}}
    value = {"iterationId": sprint["id"], "title": sprint["title"], "startDate": sprint["startDate"], "duration": sprint["duration"]} if sprint else None
    return {"id": f"PVTI_{number}", "status": {"name": status}, "sprint": value, "priority": {"name": priority} if priority else None, "content": content}


PROJECTS = {
    "team": [item("acme/infra", 7, "Deploy is flaky", "Blocked")],
    "me": [item("acme/infra", 11, "Personal todo", "Todo"), item("acme/infra", 12, "Finished thing", "Done")],
    "extra": [],
}


def closed_item(repo, number, title, days_ago, priority=None):
    closed_at = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
    content = {"__typename": "Issue", "number": number, "title": title, "url": f"https://github.com/{repo}/issues/{number}", "closedAt": closed_at, "repository": {"nameWithOwner": repo}}
    return {"priority": {"name": priority} if priority else None, "content": content}


# The backlog project's closed items: GitHub filters on the update date only, so one closed before the window can come back.
CLOSED_PROJECTS = {"me": [closed_item("me/todo", 5, "Shipped report", 5), closed_item("me/todo", 4, "Ancient chore", 45)]}
CLOSED = {"acme/infra#20", "acme/infra#31", "me/todo#5", "me/todo#4"}
GRAPHQL_CALLS: list[str] = []
STATUS_SETS: list[dict] = []
PRIORITY_SETS: list[dict] = []  # the Priority writes: an option set, or "option": None for a cleared one
SPRINT_WRITES: list[tuple[str, dict]] = []
# The iteration field of each project, as GitHub's field(name:) answers it: None when the project has no field by that name.
SPRINT_FIELDS: dict[str, dict | None] = {}
# The Priority field of each project: its name and options, whose ids differ between projects. GitHub answers null for a
# field(name:) it doesn't have.
PRIORITY_FIELDS: dict[str, dict] = {}
RESUMED: list[dict] = []
GH_API_CALLS: list[list[str]] = []  # the REST calls: a new issue's ids, and making it a sub-issue
# Another session's attached tab, and a shell that only mentions the session: neither is a tab on aaaa1111.
PS_OUTPUT = "ttys003  claude attach cccc3333\nttys004  grep claude attach aaaa1111\n??       claude --bg aaaa1111\n"


def fake_run(argv, timeout=60, cwd=None):
    cmd = " ".join(argv)
    if cmd.startswith("claude agents"):
        # Real shape: background rows carry id/state, interactive rows only sessionId/status.
        return json.dumps(
            [
                {"kind": "background", "id": "aaaa1111", "sessionId": "aaaa1111-x", "name": "fix flaky deploy", "state": "blocked", "status": None},
                {"kind": "interactive", "sessionId": "eeee5555-0000-0000", "name": "side chat", "status": "idle", "cwd": "/w", "startedAt": 1},
            ]
        )
    if cmd.startswith("gh search issues") and "closed" in argv:
        GRAPHQL_CALLS.append("search closed")
        assert argv[argv.index("--closed") + 1] == f">={(datetime.now(UTC) - timedelta(days=30)).date()}"
        closed_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        return json.dumps([{"repository": {"nameWithOwner": "acme/infra"}, "number": 20, "title": "Rotated the key", "url": "https://github.com/acme/infra/issues/20", "closedAt": closed_at}])
    if cmd.startswith("gh search issues"):
        GRAPHQL_CALLS.append("search")  # gh search spends the GraphQL budget too
        return json.dumps([{"repository": {"nameWithOwner": "acme/infra"}, "number": 9, "title": "Assigned but untouched", "url": "https://github.com/acme/infra/issues/9", "updatedAt": NOW}])
    if cmd.startswith("gh issue create"):
        repo = argv[argv.index("--repo") + 1]
        return f"\nCreating issue in {repo}\n\nhttps://github.com/{repo}/issues/77\n"
    if cmd.startswith("gh api repos/"):
        GH_API_CALLS.append(argv)
        if argv[2].endswith("/sub_issues"):
            return json.dumps({"id": 1})
        n = int(argv[2].rsplit("/", 1)[1])
        return json.dumps({"id": 9000 + n, "node_id": f"I_kw{n}", "number": n})
    if cmd.startswith("claude --bg") and "--resume" in argv:
        RESUMED.append({"argv": argv, "cwd": cwd})
        return f"backgrounded · {argv[-1][:8]} (idle — send a prompt to start)\n"
    if cmd.startswith("claude --bg"):
        return "Started background session dddd4444\n"
    if cmd.startswith("ps "):
        return PS_OUTPUT
    raise AssertionError(f"unexpected command: {cmd}")


def parent_node(repo, number, title, total=0, completed=0):
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/{repo}/issues/{number}",
        "state": "OPEN",
        "repository": {"nameWithOwner": repo},
        "subIssuesSummary": {"total": total, "completed": completed},
    }


# The flaky deploy belongs to an epic that has no card; the personal todo is a sub-issue of another card.
PARENTS = {"acme/infra#7": parent_node("acme/platform", 2, "Reliable rollouts", 4, 1), "acme/infra#11": parent_node("acme/infra", 9, "Assigned but untouched", 1, 0)}
# Each issue's sub-issues as GitHub lists them; None is one GitHub returns as null (no access), "omitted" one it counts but leaves out.
SUB_ISSUES: dict[str, list[str | None]] = {"acme/infra#9": ["acme/infra#11"]}
# Pull requests and the issues they close; any other ref is an issue.
PULLS: dict[str, dict] = {"acme/charts#40": {"state": "MERGED", "closes": ["acme/charts#3"]}}
TITLES = {"acme/infra#7": "Deploy is flaky", "acme/charts#3": "Upgrade chart"}
ASSIGNEES: dict[str, list[str]] = {}
# The PRs that close an issue, as (number, state), besides the open one acme/infra#7 always has.
CLOSING_PRS: dict[str, list[tuple[int, str]]] = {}
UNREADABLE: set[str] = set()  # refs GitHub answers null for: deleted, or no access


def with_priority(nodes, owner, query, variables):
    """The items as GitHub answers them: a Priority value only when the query asks for the project's field by its name."""
    field = PRIORITY_FIELDS.get(owner)
    asked = "$priority" in query and field is not None and variables.get("priority") == field["name"]
    return [{k: v for k, v in n.items() if k != "priority"} | ({"priority": n.get("priority")} if asked else {}) for n in nodes]


def priority_field(owner, variables):
    field = PRIORITY_FIELDS.get(owner)
    return {"options": [{"id": f"{owner}-{o.lower()}", "name": o} for o in field["options"]]} if field and variables.get("priority") == field["name"] else None


def fake_graphql(query, variables=None):
    if query.strip().startswith("{ rateLimit"):
        return {"data": {"rateLimit": {"remaining": 10, "resetAt": "2030-01-01T00:00:00Z"}}}
    if "addProjectV2ItemById" in query:
        SPRINT_WRITES.append(("add", variables))
        return {"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_new"}}}}
    if "iterationId: $iteration" in query:
        SPRINT_WRITES.append(("iteration", variables))
        return {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}}
    if "clearProjectV2ItemFieldValue" in query:
        PRIORITY_SETS.append({**variables, "option": None})
        return {"data": {"clearProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}}
    if "updateProjectV2ItemFieldValue" in query and variables["field"].startswith("PVTSSF_priority"):
        PRIORITY_SETS.append(variables)
        return {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}}
    if "updateProjectV2ItemFieldValue" in query:
        STATUS_SETS.append(variables)
        return {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}}
    if 'field(name: "Status")' in query:
        options = [{"id": "opt-todo", "name": "Todo"}, {"id": "opt-progress", "name": "In progress"}, {"id": "opt-blocked", "name": "Blocked"}, {"id": "opt-done", "name": "Done"}]
        GRAPHQL_CALLS.append(f"status field {variables['owner']}")
        return {"data": {"repositoryOwner": {"projectV2": {"id": f"PVT_{variables['owner']}", "field": {"id": "PVTSSF_status", "options": options}}}}}
    if "closedAt" in query and "projectV2" in query:
        GRAPHQL_CALLS.append(f"closed project {variables['owner']}")
        assert variables["filter"].startswith("is:closed is:issue updated:>=")
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": with_priority(CLOSED_PROJECTS[variables["owner"]], variables["owner"], query, variables)}
        return {"data": {"repositoryOwner": {"projectV2": {"items": page}}}}
    if "projectV2" in query and "items(" not in query:  # the sprint and priority writes read the field, and a new issue's id
        owner = variables["owner"]
        if "priorityField" in query:
            GRAPHQL_CALLS.append(f"priority field {owner}")
            field = priority_field(owner, variables)
            data = {"repositoryOwner": {"projectV2": {"id": f"PVT_{owner}", "priorityField": field and {"id": f"PVTSSF_priority_{owner}", **field}}}}
        else:
            GRAPHQL_CALLS.append(f"sprint field {owner}")
            data = {"repositoryOwner": {"projectV2": {"id": f"PVT_{owner}", "sprintField": SPRINT_FIELDS.get(owner)}}}
        if "issue" in variables:
            data["repository"] = {"issue": {"id": f"I_{variables['issue']}"}}
        return {"data": data}
    if "projectV2" in query:
        GRAPHQL_CALLS.append(f"project {variables['owner']}")
        project = {"items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": with_priority(PROJECTS[variables["owner"]], variables["owner"], query, variables)}}
        if "sprint" in variables:
            project["sprintField"] = SPRINT_FIELDS.get(variables["owner"])
        else:
            assert "$sprint" not in query  # a project with no sprint key asks for nothing more than before
        if "priority" in variables:
            project["priorityField"] = priority_field(variables["owner"], variables)
        else:
            assert "$priority" not in query  # nor one with no priority key
        return {"data": {"repositoryOwner": {"projectV2": project}}}
    if query.strip().startswith("{ viewer"):
        GRAPHQL_CALLS.append("viewer")
        return {"data": {"viewer": {"login": "me"}}}
    GRAPHQL_CALLS.append("refs")
    data = {}
    closes_read = int(m[1]) if (m := re.search(r"closingIssuesReferences\(first: (\d+)\)", query)) else 0

    def issue(key, direct):
        r, n = key.split("#")[0], int(key.split("#")[1])
        rich = n == 7
        node = {
            "__typename": "Issue", "number": n, "title": TITLES.get(key, f"Issue {n}"), "body": "Fails **twice** a day." if rich else "", "url": f"https://github.com/{r}/issues/{n}", "state": "CLOSED" if key in CLOSED else "OPEN", "updatedAt": NOW,
            "repository": {"nameWithOwner": r},
            "subIssuesSummary": {"total": 3 if rich else 0, "completed": 1 if rich else 0},
            "parent": PARENTS.get(key),
        }  # fmt: skip
        if direct:  # a PR's closing list reads the issues' own fields only
            subs = SUB_ISSUES.get(key, [])
            node |= {
                "labels": {"nodes": [{"name": "bug [p1]", "color": "d73a4a"}] if rich else []},
                "assignees": {"nodes": [{"login": a} for a in ASSIGNEES.get(key, [])]},
                "closedByPullRequestsReferences": {
                    "nodes": [
                        {"number": pn, "state": ps, "url": f"https://github.com/{r}/pull/{pn}", "repository": {"nameWithOwner": r}}
                        for pn, ps in [*([(50, "OPEN")] if rich else []), *CLOSING_PRS.get(key, [])]
                    ]
                },
                "subIssues": {
                    "totalCount": len(subs),
                    "nodes": [None if s is None else {"number": int(s.split("#")[1]), "repository": {"nameWithOwner": s.split("#")[0]}} for s in subs[:100] if s != "omitted"],
                },
            }
        return node

    for alias, owner, repo, num in re.findall(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\) \{ issueOrPullRequest\(number: (\d+)', query):
        key = f"{owner}/{repo}#{num}"
        if key in UNREADABLE:
            data[alias] = {"issueOrPullRequest": None}
        elif key in PULLS:
            pr = PULLS[key]
            data[alias] = {
                "issueOrPullRequest": {
                    "__typename": "PullRequest",
                    "number": int(num),
                    "state": pr["state"],
                    "url": f"https://github.com/{owner}/{repo}/pull/{num}",
                    "repository": {"nameWithOwner": f"{owner}/{repo}"},
                    "closingIssuesReferences": {"nodes": [issue(k, direct=False) for k in pr["closes"][:closes_read]]},
                }
            }
        else:
            data[alias] = {"issueOrPullRequest": issue(key, direct=True)}
    return {"data": data}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    for jid, st in JOBS.items():
        (jobs / jid).mkdir(parents=True)
        (jobs / jid / "state.json").write_text(json.dumps(st))
    monkeypatch.setattr(core, "JOBS", jobs)
    monkeypatch.setattr(core, "TRANSCRIPTS", tmp_path / "projects")
    monkeypatch.setattr(core, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(
        core, "PROJECTS", [{"owner": "me", "number": "1", "is_backlog": True}, {"owner": "team", "number": "23", "is_backlog": False}, {"owner": "extra", "number": "2", "is_backlog": False}]
    )
    monkeypatch.setattr(core, "ISSUE_REPOS", [("me/todo", "Personal"), ("team/tracker", "Team")])
    monkeypatch.setattr(core, "SESSION_CWD", tmp_path)
    monkeypatch.setattr(core, "THEME", "tavla")
    from tavla import tui

    tui.use_palette(dark=True)
    monkeypatch.setattr(core, "TERMINAL", "iterm2")
    monkeypatch.setattr(core, "UNLINKED_DAYS", 10)
    monkeypatch.setattr(core, "STATUS_FIELDS", {})
    monkeypatch.setattr(core, "PRIORITY_TARGETS", {})
    monkeypatch.setattr(core, "run", fake_run)
    monkeypatch.setattr(core, "graphql", fake_graphql)
    GRAPHQL_CALLS.clear()
    STATUS_SETS.clear()
    PRIORITY_SETS.clear()
    SPRINT_WRITES.clear()
    SPRINT_FIELDS.clear()
    PRIORITY_FIELDS.clear()
    RESUMED.clear()
    GH_API_CALLS.clear()
    UNREADABLE.clear()


@pytest.fixture
def lone_todo(monkeypatch):
    """acme/infra#11 as a board issue of its own: no parent, and acme/infra#9 lists no sub-issues."""
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#9", [])
    monkeypatch.delitem(PARENTS, "acme/infra#11")


def every_card(board):
    """Every card of the board, the ones inside a board issue's subtree too, by key."""
    out, todo = {}, list(board["cards"])
    while todo:
        c = todo.pop(0)
        out.setdefault(c["key"], c)
        todo += c["subtree"]
    return out


def test_routine_refresh_reads_github_metadata_from_cache():
    core.build_board()
    first = list(GRAPHQL_CALLS)
    # The second lookup is acme/charts#3, known only from PR 40's closing list, which reads no sub-issues.
    assert first.count("refs") == 2 and {"search", "project team", "project me", "project extra"} <= set(first)
    assert first.count("search closed") == 1 and [c for c in first if c.startswith("closed project")] == ["closed project me"]  # backlog projects only
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert GRAPHQL_CALLS == []  # search, projects and issue metadata all served from cache
    core.build_board(force=True)
    assert {"search", "refs", "project team"} <= set(GRAPHQL_CALLS)


def test_project_lists_ask_github_for_open_issues_only(monkeypatch):
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    core.build_board()
    project_queries = [q for q in queries if "fieldValueByName" in q]
    assert len(project_queries) == 3 and all('query: "is:open is:issue"' in q for q in project_queries)


def test_rate_limit_pauses_github_calls_and_keeps_failing_fast(monkeypatch):
    def limited(argv, timeout=60, cwd=None):
        if argv[:3] == ["gh", "search", "issues"]:
            raise core.RateLimited("gh search issues: API rate limit exceeded")
        if argv[:3] == ["gh", "api", "rate_limit"]:
            return json.dumps({"resources": {"graphql": {"remaining": 10, "reset": 0}, "search": {"remaining": 0, "reset": 4_000_000_000}}})
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", limited)
    board = core.build_board()
    assert core.backoff_until() == 4_000_000_000  # the search budget's reset, not the 90s default
    assert board["isOffline"] and "paused until" in board["errors"][0]
    # Nothing about the sessions' issues is cached yet, so every recent session is unlinked.
    assert [s["id"] for s in board["unlinked"]] == ["aaaa1111", "bbbb2222", "cccc3333"]
    assert all(not c["sessions"] for c in board["cards"])

    calls = []
    monkeypatch.setattr(core, "run", lambda *a, **k: calls.append(a) or "")
    monkeypatch.setattr(core, "graphql", lambda *a, **k: calls.append(a) or {})
    board = core.build_board(force=True)
    assert [c for c in calls if c[0][:1] != ["claude"]] == []  # no GitHub call while paused; the local session listing still runs
    assert board["isOffline"] and len(board["unlinked"]) == 3


def test_paused_board_links_sessions_from_cached_github_data(monkeypatch):
    online = core.build_board()
    (core.CONFIG / "backoff.json").write_text(json.dumps({"until": 4_000_000_000}))
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or (fake_run(argv) if argv[0] == "claude" else ""))
    monkeypatch.setattr(core, "graphql", lambda *a, **k: calls.append(a) or {})
    paused = core.build_board()
    assert [c for c in calls if c[0] != "claude"] == []  # only the local session listing ran
    assert paused["isOffline"] and "cached GitHub data" in paused["errors"][0]

    def strip(b):
        return [(c["key"], [s["id"] for s in c["sessions"]]) for c in b["cards"]]

    assert strip(paused) == strip(online)
    assert [s["id"] for s in paused["unlinked"]] == [s["id"] for s in online["unlinked"]]


def test_unreachable_github_keeps_the_cached_board(monkeypatch):
    online = core.build_board()

    def no_network(argv, timeout=60, cwd=None):
        if argv[0] == "gh":
            raise RuntimeError("gh search issues: error connecting to api.github.com")
        return fake_run(argv, timeout, cwd)

    def no_graphql(query, variables=None):
        raise json.JSONDecodeError("no answer", "", 0)

    monkeypatch.setattr(core, "run", no_network)
    monkeypatch.setattr(core, "graphql", no_graphql)
    offline = core.build_board(force=True)  # every cache is asked to refresh, and none can

    def strip(b):
        return [(c["key"], c["status"], c["statusItem"], [s["id"] for s in c["sessions"]]) for c in b["cards"]]

    assert strip(offline) == strip(online)
    assert any("not readable" in e for e in offline["errors"])
    assert not core.backoff_until()  # a dead network is not a rate limit: the next refresh asks again


def test_one_unreadable_project_keeps_its_cached_statuses(monkeypatch):
    core.build_board()
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 11, "Personal todo", "In progress")])

    def team_down(query, variables=None):
        return {} if "projectV2" in query and variables["owner"] == "team" else fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", team_down)
    status = {k: c["status"] for k, c in every_card(core.build_board(force=True)).items()}
    assert status["acme/infra#11"] == "In progress"  # the readable project is fresh
    assert status["acme/infra#7"] == "Blocked"  # the unreadable one keeps its last answer


def test_tui_draws_the_cached_board_before_github_answers(monkeypatch):
    import threading

    from tavla import tui

    core.build_board()  # an earlier run left its caches
    for name in ("assigned", "projects", "closed"):  # long expired, as at a morning's first start
        cache = json.loads((core.CONFIG / f"{name}-cache.json").read_text())
        (core.CONFIG / f"{name}-cache.json").write_text(json.dumps({**cache, "at": 0}))
    release = threading.Event()

    def slow_graphql(query, variables=None):
        release.wait(10)
        return fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", slow_graphql)
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 7, "Deploy is flaky", "In progress")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            for _ in range(100):
                if app.data["cards"]:
                    break
                await pilot.pause(0.05)
            assert str(app.query_one("#count-blocked").render()) == "1"  # the cached status, while GitHub is still out
            assert "refreshing" in str(app.query_one("#status").render())
            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#count-blocked").render()) == "0"  # the refresh replaced it
            assert "updated" in str(app.query_one("#status").render())

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_exhausted_graphql_budget_pauses_until_its_reset(monkeypatch):
    (core.CONFIG).mkdir(parents=True, exist_ok=True)

    def exhausted(query, variables=None):
        if query.strip().startswith("{ rateLimit"):
            return {"data": {"rateLimit": {"remaining": 0, "resetAt": "2096-10-06T12:00:00Z"}}}
        raise core.RateLimited("graphql: RATE_LIMIT API rate limit already exceeded")

    monkeypatch.setattr(core, "graphql", exhausted)
    assert core.build_board()["isOffline"]
    assert core.backoff_until() == core.parse_time_ms("2096-10-06T12:00:00Z") / 1000


def test_graphql_detects_rate_limits_from_errors_not_from_data(monkeypatch):
    class Done:
        def __init__(self, stdout, stderr=""):
            self.stdout, self.stderr, self.returncode = stdout, stderr, 0

    title = json.dumps({"data": {"r0": {"issueOrPullRequest": {"title": "Handle the API rate limit in the poller"}}}})
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: Done(title))
    assert REAL_GRAPHQL("query { x }")["data"]["r0"]["issueOrPullRequest"]["title"].endswith("poller")

    limited = json.dumps({"errors": [{"type": "RATE_LIMIT", "message": "API rate limit already exceeded for user ID 1."}]})
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: Done(limited))
    with pytest.raises(core.RateLimited):
        REAL_GRAPHQL("query { x }")


def test_groups_by_issue_status_with_session_badges():
    text = core.summary(core.build_board(), "status")
    # Not-started statuses (todo, backlog, none) share Todo; Blocked keeps its own column after In Progress.
    assert "## Todo (2)\n- acme/charts#3 Upgrade chart [~ 1s/1 live]" in text
    assert "\n- acme/infra#9 Assigned but untouched\n  - acme/infra#11 Personal todo [Todo]\n" in text  # a sub-issue sits under its board issue
    assert "## In Progress (0)\n## Blocked (1)\n- acme/infra#7 Deploy is flaky [! 1s/1 live]\n  - aaaa1111" in text
    assert "## Done (0)" in text and "Finished thing" not in text
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert cards["acme/infra#7"]["statusColumn"] == "blocked"  # its own status survives the merge
    assert "## Unlinked sessions (1)\n- cccc3333" in text


def test_cards_carry_prs_labels_and_sub_issues():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    flaky = cards["acme/infra#7"]
    assert flaky["prs"] == [{"key": "acme/infra#50", "url": "https://github.com/acme/infra/pull/50", "state": "OPEN"}]
    assert flaky["labels"] == [{"name": "bug [p1]", "color": "d73a4a"}]
    assert flaky["subIssues"] == {"total": 3, "completed": 1}
    assert flaky["body"] == "Fails **twice** a day."
    # A session's own PR counts on the card it works on.
    assert [(p["key"], p["state"]) for p in cards["acme/charts#3"]["prs"]] == [("acme/charts#40", "MERGED")]
    # Issues known only from search are enriched too.
    assert cards["acme/infra#9"]["labels"] == [] and cards["acme/infra#9"]["prs"] == []


def test_groups_by_session_state():
    text = core.summary(core.build_board(), "session")
    # Needs-you and working share Active, needs-you first.
    assert "## Active (2)\n- acme/infra#7 Deploy is flaky [Blocked]\n  - aaaa1111 blocked" in text
    assert "\n- acme/charts#3 Upgrade chart\n  - bbbb2222 working" in text.split("## Idle")[0]
    assert "## No session (1)\n- acme/infra#9 Assigned but untouched\n  - acme/infra#11 Personal todo [Todo]" in text


def test_link_moves_session_onto_issue_and_unlink_moves_it_back():
    assert core.main(["link", "cccc3333", "acme/infra#9"]) == 0
    text = core.summary(core.build_board(), "session")
    assert "## Unlinked sessions (0)" in text and "## Idle (1)\n- acme/infra#9" in text
    assert core.main(["unlink", "cccc3333"]) == 0
    assert "## Unlinked sessions (1)" in core.summary(core.build_board(), "session")


def test_new_session_names_and_links_it(monkeypatch):
    calls, cwds = [], []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or cwds.append(cwd) or fake_run(argv))
    assert core.new_session("https://github.com/acme/infra/issues/9", "", "Assigned but untouched") == "dddd4444"
    assert cwds[-1] == core.SESSION_CWD
    argv = calls[-1]
    assert argv[:4] == ["claude", "--bg", "--name", "infra#9 Assigned but untouched"]
    assert argv[4].startswith("https://github.com/acme/infra/issues/9\n\n")
    assert core.load_links() == {"dddd4444": ["acme/infra#9"]}


def test_new_session_with_a_prompt_leaves_the_name_to_claude(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    core.new_session("acme/infra#9", "why is the plan failing?", "Assigned but untouched")
    assert "--name" not in calls[-1]
    assert calls[-1][2] == "https://github.com/acme/infra/issues/9\n\nwhy is the plan failing?"


def test_interactive_sessions_are_listed_and_linkable_but_not_attached(capsys):
    board = core.build_board()
    assert not board["errors"]
    assert [s["id"] for s in board["cards"][0]["sessions"]] == ["aaaa1111"]  # background row not duplicated
    core.main(["link", "eeee5555", "acme/infra#9"])
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["state"], s["isInteractive"]) for s in card["sessions"]] == [("eeee5555", "idle", True)]
    assert core.main(["attach", "eeee5555", "--dry-run"]) == 1
    assert "interactive session" in capsys.readouterr().err


def test_attach_opens_a_named_ghostty_tab_when_the_terminal_is_ghostty(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or "")
    monkeypatch.setattr(core, "TERMINAL", "ghostty")
    cmd = core.attach("aaaa1111", "fix flaky deploy", cwd="/Users/me/Code/my repo")
    osa = calls[-1]
    assert osa[0] == "osascript" and 'tell application "Ghostty"' in osa[2] and "iTerm2" not in osa[2]
    # The same shell line as in iTerm2, plus the tab name for the name override.
    assert osa[3:] == [cmd, "fix flaky deploy"] and "cd '/Users/me/Code/my repo' && " in cmd
    core.attach("bbbb2222")
    assert calls[-1][4] == "bbbb2222"


def test_config_picks_the_terminal_and_rejects_an_unknown_one(monkeypatch):
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text('terminal = "Ghostty"\n')
    core.load_config()
    assert core.TERMINAL == "ghostty"
    # Without the key the detected terminal stays.
    (core.CONFIG / "config.toml").write_text("")
    core.load_config()
    assert core.TERMINAL == "ghostty"
    (core.CONFIG / "config.toml").write_text('terminal = "xterm"\n')
    with pytest.raises(ValueError, match="terminal must be one of iterm2, ghostty"):
        core.load_config()


def test_attach_opens_an_iterm_tab_in_the_session_directory(monkeypatch):
    calls = []
    real_run = core.run
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("" if argv[0] == "osascript" else real_run(argv, timeout)))
    assert core.main(["attach", "aaaa1111"]) == 0
    osa = calls[-1]
    assert osa[0] == "osascript" and 'tell application "iTerm2"' in osa[2]
    # The tail closes the tab once the session is deleted: its job directory is then gone.
    assert osa[3:] == [
        f"printf '\\033]1;%s\\007' 'fix flaky deploy' && cd '/Users/me/Code/my repo' && CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude attach aaaa1111; [ -d {core.JOBS / 'aaaa1111'} ] || exit",
        "",  # no tab is attached to it yet
    ]
    # A session with no recorded directory starts where new sessions do.
    core.attach("bbbb2222", "chart bump")
    assert calls[-1][3] == f"printf '\\033]1;%s\\007' 'chart bump' && cd {core.SESSION_CWD} && CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 claude attach bbbb2222; [ -d {core.JOBS / 'bbbb2222'} ] || exit"


def test_attach_switches_to_the_iterm_tab_already_attached_to_the_session(monkeypatch, capsys):
    calls = []
    ps = "ttys003  claude attach cccc3333\nttys007  /opt/homebrew/bin/claude attach aaaa1111\n"
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("focused\n" if argv[0] == "osascript" else ps))
    assert core.main(["attach", "aaaa1111"]) == 0
    assert calls[-1][0] == "osascript" and calls[-1][4] == "/dev/ttys007"
    assert capsys.readouterr().out.strip() == "switched to the tab already attached to aaaa1111"
    # ps failing falls back to a new tab rather than failing the attach.
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or ("opened\n" if argv[0] == "osascript" else (_ for _ in ()).throw(RuntimeError("ps: denied"))))
    assert core.attach("aaaa1111", "fix flaky deploy").endswith("|| exit") and calls[-1][4] == ""


def test_tui_says_when_attach_switched_to_an_existing_tab(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": "")
    notes = []

    async def go():
        app = tui.BoardApp()
        async with app.run_test(size=(160, 40)) as pilot:
            await app.workers.wait_for_complete()
            app.notify = lambda msg, **kw: notes.append(msg)
            app.attach({"id": "aaaa1111", "name": "fix flaky deploy"})
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(go())
    assert notes == ["Attached aaaa1111 in its existing iTerm2 tab"]


def test_tui_draws_columns_and_attaches_selected_session(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append((sid, cwd)) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#count-blocked").render()) == "1"
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            assert app.query_one("#detail-body", tui.Markdown).source == "Fails **twice** a day."  # the body, not the card again
            assert str(app.query_one("#detail-link").render()) == "infra #7"

            card = app.query_one("#col-blocked CardItem")
            texts = [str(lb.render()) for lb in card.query("Label")]
            assert texts[0] == "Deploy is flaky"  # the title leads the card
            meta = next(t for t in texts if "PR" in t)
            assert "needs you" in meta and "1 PR" in meta and "☑ 1/3" in meta and "Blocked" not in meta  # the column already says it
            assert any("bug [p1]" in t for t in texts)  # label text is escaped, not read as markup
            link = card.query_one(tui.IssueLink)
            assert (str(link.render()), link.url) == ("infra #7", "https://github.com/acme/infra/issues/7")

            opened = []
            app.open_url = lambda url, new_tab=True: opened.append(url)
            # Cards mount asynchronously; click only once the layout has settled so the link is where it is drawn.
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            await pilot.click(link)
            await pilot.pause()
            assert opened == ["https://github.com/acme/infra/issues/7"]
            assert not app.query_one("#sessions").has_focus  # the click did not select the card
            blocked.focus()
            await pilot.pause()
            await pilot.press("enter")  # card -> its sessions
            await pilot.press("enter")  # session -> attach
            await app.workers.wait_for_complete()
            await pilot.press("g")
            await pilot.pause()
            assert str(app.query_one("#count-active").render()) == "2"
            assert app.query_one("#header-active").has_class("alert")  # a card in it needs you

    asyncio.run(scenario())
    assert attached == [("aaaa1111", "/Users/me/Code/my repo")]


def test_tui_footer_clips_key_hints_in_a_narrow_terminal():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(60, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            footer = app.query_one(tui.Footer)
            assert footer.virtual_size.width > footer.size.width  # the hints overflow
            assert footer.scrollable_content_region.height == 1  # still drawn, no scrollbar in their place

    asyncio.run(scenario())


def test_tui_refresh_keeps_focus_and_selection():
    import copy
    import inspect

    async def settle(result):
        if inspect.isawaitable(result):
            await result

    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(180, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = app.query_one("#col-todo")
            col.focus()
            await pilot.press("down", "down")  # second card in No status
            await pilot.pause()
            picked = app.item_key(col.highlighted_child)
            assert picked is not None and col.index == 1
            before = list(col.children)

            # A refresh that changes another column and leaves this one alone.
            data = copy.deepcopy(app.data)
            data["unlinked"][0]["name"] = "Renamed elsewhere"
            await settle(app.apply(data))
            await pilot.pause()
            assert app.focused is col and col.index == 1 and app.item_key(col.highlighted_child) == picked
            assert list(col.children) == before  # unchanged column was not redrawn
            assert app.current_key() == picked  # the detail panel stayed on the picked card

            # A refresh that changes this column keeps the same card highlighted.
            data = copy.deepcopy(data)
            for c in data["cards"]:
                if core.column_of(c, "status") == "todo":
                    c["title"] += " (edited)"
            await settle(app.apply(data))
            await pilot.pause()
            assert app.focused is col and app.item_key(col.highlighted_child) == picked
            assert app.current_key() == picked

    asyncio.run(scenario())


def test_tui_list_view_groups_rows_and_keeps_the_cursor_off_headings(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            groups = [(r.group["title"], r.group["count"], r.has_class("alert")) for r in lv.query(tui.GroupRow)]
            assert ("Blocked", 1, True) in groups and groups[-1][0] == "Unlinked"
            assert not any(count == 0 for _, count, _ in groups)  # empty groups are left out
            lv.focus()
            lv.index = None
            await pilot.press("down")
            await pilot.pause()
            assert isinstance(lv.highlighted_child, tui.CardRow)  # the first heading is stepped over
            for _ in range(len(lv.children)):
                if app.current_key() == "card:acme/infra#7":
                    break
                await pilot.press("down")
            assert str(app.query_one("#detail-link").render()) == "infra #7"
            await pilot.press("enter", "enter")  # row -> its sessions -> attach
            await app.workers.wait_for_complete()
            await pilot.press("g")  # grouping switches within the list view
            await pilot.pause()
            assert next(r.group["title"] for r in app.query(tui.GroupRow)) == "Active"
            assert app.current_key() == "card:acme/infra#7"
            await pilot.press("v")  # and back to columns
            await pilot.pause()
            assert app.query_one("#count-active") and not app.query("#col-list")

    asyncio.run(scenario())
    assert attached == ["aaaa1111"]


def test_tui_list_view_tab_moves_between_groups_then_to_sessions():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            lv.focus()
            titles = [r.group["title"] for r in lv.query(tui.GroupRow)]

            def group_of_cursor():
                return next(n.group["title"] for n in reversed(lv.children[: lv.index]) if isinstance(n, tui.GroupRow))

            await pilot.pause()
            assert group_of_cursor() == titles[0]  # focusing the list highlights its first row
            seen = [titles[0]]
            for _ in titles[1:]:
                await pilot.press("tab")
                seen.append(group_of_cursor())
                assert not lv.children[lv.index].disabled  # lands on the group's first row, not its heading
            assert seen == titles
            await pilot.press("shift+tab")
            assert group_of_cursor() == titles[-2]
            await pilot.press("tab", "tab")  # past the last group: on to the sessions panel
            assert app.focused is app.query_one("#sessions")
            await pilot.press("shift+tab")  # back into the list
            assert app.focused is lv

    asyncio.run(scenario())


def test_tui_tab_to_another_column_shows_its_card_in_the_detail():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            cols = [lv for lv in app.query(".col ListView").results(tui.CardList) if lv.children]
            assert len(cols) > 1
            for lv in reversed(cols):  # every column already has a highlighted card, so tab moves no cursor
                lv.focus()
                lv.index = 0
                await pilot.pause()
            assert app.current is not None and app.current is tui.BoardApp.payload(cols[0].highlighted_child)
            while True:  # tab past any empty column to the next card
                await pilot.press("tab")
                await pilot.pause()
                if app.focused in cols:
                    break
            assert app.focused is not cols[0]
            assert app.current_key() == tui.BoardApp.item_key(app.focused.highlighted_child)
            sessions = app.current.get("sessions", [app.current])
            assert [r.sess["id"] for r in app.query_one("#sessions").children] == [s["id"] for s in sessions]

    asyncio.run(scenario())


def test_tui_home_and_end_jump_to_the_first_and_last_row():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = next(lv for lv in app.query(".col ListView").results(tui.CardList) if len(lv.children) > 1)
            col.focus()
            await pilot.press("end")
            assert col.index == len(col.children) - 1
            await pilot.press("home")
            assert col.index == 0
            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            lv.focus()
            await pilot.press("end")
            assert lv.index == len(lv.children) - 1
            assert app.current_key() == tui.BoardApp.item_key(lv.children[-1])  # the detail follows the jump
            await pilot.press("home")
            assert lv.index == 1  # the first row, not the group heading above it

    asyncio.run(scenario())


def test_tui_enter_on_a_single_session_card_opens_its_sessions_without_attaching(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            assert len(app.current["sessions"]) == 1
            # Enter reaching the app rather than the list (nothing focused) must not attach either.
            app.set_focus(None)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert app.focused is app.query_one("#sessions") and attached == []
            await pilot.press("enter")  # from the sessions panel it attaches
            await app.workers.wait_for_complete()
            assert attached == ["aaaa1111"]

    asyncio.run(scenario())


def test_tui_clicking_a_card_selects_it_and_keeps_the_focus_on_the_board():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            blocked = app.query_one("#col-blocked")
            card = blocked.query_one(tui.CardItem)
            assert card.card["sessions"]  # a card with sessions, which enter would move to
            await pilot.click(card.query_one(".card-title"))
            await pilot.pause()
            assert app.focused is blocked and blocked.highlighted_child is card
            assert app.current_key() == tui.BoardApp.item_key(card)

            await pilot.press("v")
            await pilot.pause()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            lv = app.query_one("#col-list")
            row = next(r for r in lv.children if isinstance(r, tui.CardRow) and r.card["sessions"])
            await pilot.click(row)
            await pilot.pause()
            assert app.focused is lv and lv.highlighted_child is row
            assert app.current_key() == tui.BoardApp.item_key(row)

    asyncio.run(scenario())


def test_create_issue_assigns_me_and_shows_on_the_next_refresh_without_a_search(monkeypatch):
    core.build_board()  # fills the assigned-issue cache
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    issue = core.create_issue("me/todo", " Write it down ", "why")
    assert issue == {"key": "me/todo#77", "url": "https://github.com/me/todo/issues/77", "title": "Write it down"}
    assert calls[-1] == ["gh", "issue", "create", "--repo", "me/todo", "--title", "Write it down", "--body", "why", "--assignee", "@me"]
    keys = [c["key"] for c in core.build_board()["cards"]]
    assert "me/todo#77" in keys and "acme/infra#9" in keys
    assert not any(a[:3] == ["gh", "search", "issues"] for a in calls)  # the cache was still fresh

    core.create_issue("team/tracker", "Team thing", assign=False)
    assert "--assignee" not in calls[-1]
    with pytest.raises(ValueError):
        core.create_issue("me/todo", "  ")


def test_tui_new_issue_defaults_to_personal_then_starts_and_attaches_a_session(monkeypatch):
    from tavla import tui

    created, started, attached = [], [], []
    monkeypatch.setattr(
        core,
        "create_issue",
        lambda repo, title, body="", assign=True: created.append((repo, title, body, assign)) or {"key": f"{repo}#77", "url": f"https://github.com/{repo}/issues/77", "title": title},
    )
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": started.append((target, prompt)) or "dddd4444")
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue) and not app.screen.query("#issue-sprint")  # no sprint project
            await pilot.press("enter")  # no title yet: stays open
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue) and created == []
            await pilot.press(*"Personal one")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert created == [("me/todo", "Personal one", "", True)]
            assert isinstance(app.screen, tui.AskPrompt)
            long = "go " * 40  # wider than the box: it wraps onto more lines instead of scrolling
            await pilot.press(*long)
            await pilot.pause()
            box = app.screen.query_one("#prompt")
            assert box.region.height > 3 and box.wrapped_document.height > 1
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == [("https://github.com/me/todo/issues/77", long.strip())] and attached == ["dddd4444"]

            # The team repo is one pick away; board keys typed on the dialog's controls do nothing.
            await pilot.press("i")
            await pilot.pause()
            await pilot.press(*"Team one")
            await pilot.press("shift+tab")
            await pilot.pause()
            assert isinstance(app.focused, tui.RadioSet)
            await pilot.press("down", "enter", "v", "n")
            await pilot.pause()
            assert app.view == "board" and isinstance(app.screen, tui.NewIssue)
            await pilot.press("ctrl+s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert created[-1][0] == "team/tracker"
            await pilot.press("escape")  # no session this time
            await app.workers.wait_for_complete()
            assert len(started) == 1

    asyncio.run(scenario())


def test_start_progress_moves_a_todo_card_on_its_own_project_and_the_next_refresh_shows_it():
    cards = every_card(core.build_board())
    todo, blocked = cards["acme/infra#11"], cards["acme/infra#7"]
    assert todo["statusItem"] == {"project": "me/1", "itemId": "PVTI_11"}
    assert core.start_progress(blocked) is False and STATUS_SETS == []  # only Todo moves
    assert core.start_progress(todo) is True
    assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_status", "option": "opt-progress"}]
    GRAPHQL_CALLS.clear()
    card = every_card(core.build_board())["acme/infra#11"]  # a sub-issue of acme/infra#9
    assert (card["status"], card["statusColumn"]) == ("In progress", "progress")
    assert not any(c.startswith("project") for c in GRAPHQL_CALLS)  # from the patched cache


def test_set_status_moves_a_card_to_any_status_of_its_project_and_reads_the_options_once():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    GRAPHQL_CALLS.clear()
    assert core.set_status(cards["acme/infra#7"], "done") == "Done"  # the name is matched ignoring case
    assert core.set_status(cards["acme/infra#7"], "Todo") == "Todo"
    assert STATUS_SETS == [{"project": "PVT_team", "item": "PVTI_7", "field": "PVTSSF_status", "option": o} for o in ("opt-done", "opt-todo")]
    assert GRAPHQL_CALLS == ["status field team"]
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#7")
    assert (card["status"], card["statusColumn"]) == ("Todo", "todo")
    with pytest.raises(RuntimeError, match="has no Status option Parked"):
        core.set_status(card, "Parked")
    with pytest.raises(RuntimeError, match="acme/infra#9 is on none of the configured projects"):
        core.set_status(cards["acme/infra#9"], "Done")


def test_an_issue_with_no_status_takes_one_on_the_first_project_it_is_on(monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 11, "Personal todo", None)])
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 11, "Personal todo", None)])
    card = every_card(core.build_board())["acme/infra#11"]
    assert (card["status"], card["statusItem"]) == ("", {"project": "me/1", "itemId": "PVTI_11"})
    # A project that does give it a status wins over an earlier one that gives none.
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 11, "Personal todo", "Blocked")])
    card = every_card(core.build_board(force=True))["acme/infra#11"]
    assert (card["status"], card["statusItem"]) == ("Blocked", {"project": "team/23", "itemId": "PVTI_11"})


@pytest.fixture
def chain(monkeypatch):
    """acme/infra#9 (Todo on team) > #40 (Todo on extra) > #41 (Blocked on team) > #42 (Todo on me); #11 is a board issue of its own."""
    monkeypatch.delitem(PARENTS, "acme/infra#11")
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#9", ["acme/infra#40"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#40", ["acme/infra#41"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#41", ["acme/infra#42"])
    monkeypatch.setitem(PROJECTS, "team", [*PROJECTS["team"], item("acme/infra", 9, "Assigned but untouched", "Todo"), item("acme/infra", 41, "Issue 41", "Blocked")])
    monkeypatch.setitem(PROJECTS, "extra", [item("acme/infra", 40, "Issue 40", "Todo")])
    monkeypatch.setitem(PROJECTS, "me", [*PROJECTS["me"], item("acme/infra", 42, "Issue 42", "Todo")])


def progress(project, number):
    """The status write that moves project item PVTI_<number> to In Progress."""
    return {"project": f"PVT_{project}", "item": f"PVTI_{number}", "field": "PVTSSF_status", "option": "opt-progress"}


CHAIN = ["acme/infra#9", "acme/infra#40", "acme/infra#41", "acme/infra#42"]


def test_in_progress_on_a_sub_issue_moves_its_todo_ancestors_on_their_own_projects_and_leaves_a_blocked_one(chain):
    board = core.build_board()
    assert core.move_ancestors(board, "acme/infra#42", "Blocked") == ([], [])  # only starting work travels upward
    assert STATUS_SETS == []
    assert core.move_ancestors(board, "acme/infra#42", "In progress") == (["acme/infra#40", "acme/infra#9"], [])
    assert STATUS_SETS == [progress("extra", 40), progress("team", 9)]
    cards = every_card(core.build_board())
    assert [cards[k]["status"] for k in CHAIN] == ["In progress", "In progress", "Blocked", "Todo"]


@pytest.fixture
def opened_prs(chain, monkeypatch):
    """A draft PR is open on my acme/infra#42 and on someone else's #40; my #11 has only a merged PR and a session's PR that closes nothing."""
    monkeypatch.setitem(ASSIGNEES, "acme/infra#42", ["me"])
    monkeypatch.setitem(CLOSING_PRS, "acme/infra#42", [(60, "OPEN")])
    monkeypatch.setitem(ASSIGNEES, "acme/infra#40", ["octocat"])
    monkeypatch.setitem(CLOSING_PRS, "acme/infra#40", [(61, "OPEN")])
    monkeypatch.setitem(ASSIGNEES, "acme/infra#11", ["Me"])
    monkeypatch.setitem(CLOSING_PRS, "acme/infra#11", [(62, "MERGED")])
    monkeypatch.setitem(PULLS, "acme/infra#64", {"state": "OPEN", "closes": []})
    job = core.JOBS / "ffff6666"
    job.mkdir()
    children = [{"kind": "pr", "href": "https://github.com/acme/infra/pull/64"}]
    (job / "state.json").write_text(json.dumps({"name": "side work", "state": "working", "intent": "acme/infra#11 tidy", "children": children, "updatedAt": NOW}))


def test_my_todo_issue_with_an_open_closing_pr_moves_to_in_progress_with_its_ancestors_once(opened_prs):
    board = core.build_board()
    assert STATUS_SETS == []
    assert core.move_issues_with_open_prs(board) == ["acme/infra#42", "acme/infra#40", "acme/infra#9"]
    assert STATUS_SETS == [progress("extra", 40), progress("team", 9), progress("me", 42)]  # the ancestors first
    assert [every_card(board)[k]["statusColumn"] for k in CHAIN] == ["progress", "progress", "blocked", "progress"]  # shown at once
    cards = every_card(core.build_board())
    assert [cards[k]["status"] for k in CHAIN] == ["In progress", "In progress", "Blocked", "In progress"]
    core.set_status(cards["acme/infra#42"], "Todo")  # moved back by hand: it stays there
    STATUS_SETS.clear()
    board = core.build_board()
    assert core.move_issues_with_open_prs(board) == [] and STATUS_SETS == []
    assert every_card(board)["acme/infra#42"]["status"] == "Todo"


def test_printing_the_board_moves_nothing_and_a_refresh_with_nothing_to_move_calls_github_for_nothing_more(opened_prs, capsys):
    core.build_board()
    assert core.main(["dump"]) == 0 and core.main(["json"]) == 0
    assert STATUS_SETS == [] and not (core.CONFIG / "moved.json").exists()
    assert core.move_issues_with_open_prs(core.build_board()) == ["acme/infra#42", "acme/infra#40", "acme/infra#9"]
    GRAPHQL_CALLS.clear()
    assert core.move_issues_with_open_prs(core.build_board()) == [] and GRAPHQL_CALLS == []


def test_a_failed_or_paused_automatic_move_is_tried_again_at_the_next_refresh(opened_prs, monkeypatch):
    def refuse(query, variables=None):
        if "singleSelectOptionId" in query:
            return {"errors": [{"message": "no access"}]}
        return fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", refuse)
    board = core.build_board()
    assert core.move_issues_with_open_prs(board) == []
    refused = [f"could not move acme/infra#{n} to In Progress: status not changed: no access" for n in (40, 9, 42)]
    assert board["errors"][:3] == refused  # first, where the status line shows them
    assert every_card(board)["acme/infra#42"]["status"] == "Todo"
    monkeypatch.setattr(core, "graphql", fake_graphql)
    (core.CONFIG / "backoff.json").write_text(json.dumps({"until": 4_000_000_000}))
    assert core.move_issues_with_open_prs(core.build_board()) == [] and STATUS_SETS == []  # nothing is sent while GitHub calls are paused
    (core.CONFIG / "backoff.json").unlink()
    assert core.move_issues_with_open_prs(core.build_board())[0] == "acme/infra#42"


def test_a_rate_limit_while_the_ancestors_move_leaves_the_issue_in_todo_and_the_next_refresh_moves_it_and_them(opened_prs, monkeypatch):
    def limited(query, variables=None):
        if "singleSelectOptionId" in query and variables["item"] == "PVTI_9":
            raise core.RateLimited("graphql: API rate limit exceeded")
        return fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", limited)
    board = core.build_board()
    assert core.move_issues_with_open_prs(board) == ["acme/infra#40"]  # moved before the limit hit, so the status line names it
    assert core.backoff_until() > datetime.now(UTC).timestamp()  # GitHub calls pause
    assert every_card(board)["acme/infra#42"]["status"] == "Todo" and not (core.CONFIG / "moved.json").exists()
    monkeypatch.setattr(core, "graphql", fake_graphql)
    (core.CONFIG / "backoff.json").unlink()
    STATUS_SETS.clear()
    assert core.move_issues_with_open_prs(core.build_board()) == ["acme/infra#42", "acme/infra#9"]
    assert STATUS_SETS == [progress("team", 9), progress("me", 42)]


def test_tui_an_issue_with_an_open_closing_pr_is_in_progress_after_the_refresh_and_moved_back_it_stays(lone_todo, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(ASSIGNEES, "acme/infra#11", ["me"])
    monkeypatch.setitem(CLOSING_PRS, "acme/infra#11", [(60, "OPEN")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "acme/infra#11" in shown(app)["progress"]
            assert "moved acme/infra#11 to In Progress" in str(app.query_one("#status").content)
            assert STATUS_SETS == [progress("me", 11)]
            await select_card(app, pilot, "acme/infra#11")
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("1")  # back to Todo
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.action_refresh()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "acme/infra#11" in shown(app)["todo"] and len(STATUS_SETS) == 2
            assert "moved" not in str(app.query_one("#status").content)

    asyncio.run(scenario())


def test_tui_u_or_n_to_in_progress_on_a_sub_issue_takes_its_todo_ancestors_along(chain, monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            for key in CHAIN[1:]:
                await pilot.press("enter")
                await pilot.pause()
                await select_card(app, pilot, key)
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("3")  # Blocked: no ancestor moves
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert STATUS_SETS == [{**progress("me", 42), "option": "opt-blocked"}]
            await select_card(app, pilot, "acme/infra#42")
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("2")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert STATUS_SETS[1:] == [progress("me", 42), progress("extra", 40), progress("team", 9)]
            assert any("acme/infra#40, acme/infra#9" in str(n.message) for n in app._notifications)
            assert [every_card(app.data)[k]["status"] for k in CHAIN] == ["In progress", "In progress", "Blocked", "In progress"]

            STATUS_SETS.clear()
            await select_card(app, pilot, "acme/infra#42")
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("1")  # and Todo, to start it with n
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("escape", "escape")  # up to #40, which goes back to Todo too
            await pilot.pause()
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("1")
            await app.workers.wait_for_complete()
            await pilot.pause()
            STATUS_SETS.clear()
            for key in CHAIN[1:3]:  # down again to #42
                await select_card(app, pilot, key)
                await pilot.press("enter")
                await pilot.pause()
            await select_card(app, pilot, "acme/infra#42")
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("enter")  # In Progress is ticked on a Todo issue
            await app.workers.wait_for_complete()
            assert STATUS_SETS == [progress("me", 42), progress("extra", 40)]  # #9 is in progress already

    asyncio.run(scenario())


def test_tui_u_lists_the_project_statuses_and_a_number_or_enter_sets_one(lone_todo, monkeypatch):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def press_u(column, key):
                col = app.query_one(f"#col-{column}")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if getattr(it, "card", {}).get("key") == key)
                await pilot.pause()
                await pilot.press("u")
                await app.workers.wait_for_complete()
                await pilot.pause()

            await press_u("todo", "acme/infra#11")
            assert isinstance(app.screen, tui.PickStatus)
            options = app.screen.query_one("#statuses", tui.OptionList)
            assert [str(o.prompt).split("  ")[1] for o in options.options] == ["Todo", "In progress", "Blocked", "Done"]
            assert options.highlighted == 0 and "current" in str(options.options[0].prompt)
            await pilot.press("3")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, tui.PickStatus)
            assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_status", "option": "opt-blocked"}]
            assert "acme/infra#11" in [it.card["key"] for it in app.query_one("#col-blocked").children]

            await press_u("blocked", "acme/infra#11")
            assert app.screen.query_one("#statuses", tui.OptionList).highlighted == 2
            await pilot.press("up", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert STATUS_SETS[-1]["option"] == "opt-progress" and len(STATUS_SETS) == 2

            await press_u("progress", "acme/infra#11")
            await pilot.press("enter")  # the current status: nothing to set
            await app.workers.wait_for_complete()
            await press_u("progress", "acme/infra#11")
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            assert not isinstance(app.screen, tui.PickStatus) and len(STATUS_SETS) == 2

            await press_u("todo", "acme/infra#9")  # assigned, on no project
            assert not isinstance(app.screen, tui.PickStatus)
            assert any("acme/infra#9 is on none of the projects" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def test_tui_new_session_offers_in_progress_only_on_todo_cards(lone_todo, monkeypatch):
    from tavla import tui

    started, moved = [], []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": started.append(target) or "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: moved.append(card["key"]) or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def select(column, key):
                col = app.query_one(f"#col-{column}")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if it.card["key"] == key)
                await pilot.pause()

            await select("todo", "acme/infra#11")
            await pilot.press("n")
            await pilot.pause()
            assert app.screen.query_one("#to-progress", tui.Checkbox).value is True
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == ["https://github.com/acme/infra/issues/11"] and moved == ["acme/infra#11"]

            await select("todo", "acme/infra#11")
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")  # untick it
            await app.workers.wait_for_complete()
            assert len(started) == 2 and moved == ["acme/infra#11"]

            await select("todo", "acme/infra#9")  # assigned, on no project: no status to move
            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")
            await pilot.press("escape")

            await select("blocked", "acme/infra#7")
            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")

    asyncio.run(scenario())


BACKLOG = [item("acme/infra", 21, "Someday thing", "Backlog"), item("acme/infra", 11, "Personal todo", "Todo"), item("acme/infra", 22, "Another someday", "Backlog")]


def test_backlog_cards_sort_after_the_other_todo_cards(lone_todo, monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    board = core.build_board()
    todo = [c["key"] for c in core.column_cards(board["cards"], "todo", "status")]
    assert todo[-2:] == ["acme/infra#21", "acme/infra#22"] and len(todo) == 5
    # By session state nothing is reordered.
    assert core.column_cards(board["cards"], "backlog", "session") == [c for c in board["cards"] if c["sessionColumn"] == "backlog"]
    text = core.summary(board, "status")
    assert text.index("Personal todo") < text.index("Someday thing")


def test_start_progress_moves_a_backlog_card_too(monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#21")
    assert core.start_progress(card) is True
    assert STATUS_SETS == [{"project": "PVT_me", "item": "PVTI_21", "field": "PVTSSF_status", "option": "opt-progress"}]


def test_tui_backlog_cards_sit_dimmed_under_a_divider_at_the_bottom_of_todo(lone_todo, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "me", BACKLOG)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            todo = app.query_one("#col-todo")
            kinds = [type(it).__name__ for it in todo.children]
            assert kinds == ["CardItem"] * 3 + ["Divider"] + ["CardItem"] * 2
            assert [it.card["key"] for it in todo.children[4:]] == ["acme/infra#21", "acme/infra#22"]
            assert [it.has_class("is-backlog") for it in todo.children if isinstance(it, tui.CardItem)] == [False] * 3 + [True] * 2
            divider = todo.children[3]
            assert [str(lb.render()) for lb in divider.query(tui.Label)] == ["Backlog", "2"]
            assert str(app.query_one("#count-todo").render()) == "5"  # the divider is not counted
            assert todo.index is None  # a fresh column starts with no cursor, not on the card under the divider
            todo.focus()
            todo.index = 2
            await pilot.press("down")
            await pilot.pause()
            assert todo.index == 4 and app.current["key"] == "acme/infra#21"  # the cursor steps over the divider
            await pilot.press("up")
            assert todo.index == 2

            await pilot.press("slash", *"someday", "enter")  # only Backlog cards left: the divider still heads them
            await pilot.pause()
            assert [type(it).__name__ for it in todo.children] == ["Divider", "CardItem", "CardItem"]
            assert app.current["key"] == "acme/infra#21"
            await pilot.press("slash", "escape")
            await pilot.pause()

            await pilot.press("v")
            await pilot.pause()
            lv = app.query_one("#col-list")
            names = [type(it).__name__ for it in lv.children]
            at = names.index("Divider")
            assert names.count("Divider") == 1 and names[at + 1 : at + 3] == ["CardRow", "CardRow"]
            assert [it.card["key"] for it in lv.children[at + 1 : at + 3]] == ["acme/infra#21", "acme/infra#22"]
            assert all(it.has_class("is-backlog") for it in lv.children[at + 1 : at + 3])
            assert next(r.group for r in lv.query(tui.GroupRow) if r.group["title"] == "Todo")["count"] == 5

            await pilot.press("g")  # by session state Backlog is an ordinary status again
            await pilot.pause()
            assert not app.query(tui.Divider) and not app.query(".is-backlog")

    asyncio.run(scenario())


def test_tui_new_session_on_a_backlog_card_offers_in_progress_unticked(monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "me", BACKLOG)
    started, moved = [], []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": started.append(target) or "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: moved.append(card["key"]) or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            async def select(key):
                col = app.query_one("#col-todo")
                col.focus()
                col.index = next(i for i, it in enumerate(col.children) if app.item_key(it) == f"card:{key}")
                await pilot.pause()

            await select("acme/infra#21")
            await pilot.press("n")
            await pilot.pause()
            box = app.screen.query_one("#to-progress", tui.Checkbox)
            assert box.value is False and str(box.label) == "Move the issue from Backlog to In Progress"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert len(started) == 1 and moved == []

            await select("acme/infra#21")
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")  # tick it
            await app.workers.wait_for_complete()
            assert len(started) == 2 and moved == ["acme/infra#21"]

    asyncio.run(scenario())


def test_tui_new_session_attaches_only_when_ticked(monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": "dddd4444")
    monkeypatch.setattr(core, "new_unlinked_session", lambda prompt, name="": "eeee5555")
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            col = app.query_one("#col-blocked")
            col.focus()
            col.index = next(i for i, it in enumerate(col.children) if it.card["key"] == "acme/infra#7")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            assert app.screen.query_one("#attach-now", tui.Checkbox).value is False
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert attached == []

            col.focus()
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            await pilot.press("tab", "space", "enter")
            await app.workers.wait_for_complete()
            assert attached == ["dddd4444"]

            await pilot.press("N")
            await pilot.pause()
            await pilot.press(*"what is x", "tab", "space", "enter")
            await app.workers.wait_for_complete()
            assert attached == ["dddd4444", "eeee5555"]

    asyncio.run(scenario())


def test_filter_matches_every_word_across_title_ref_status_labels_and_sessions():
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    flaky = cards["acme/infra#7"]
    for query in ("FLAKY", "infra#7", "blocked", "p1", "deploy bug", "fix flaky deploy"):
        assert core.matches(flaky, query), query
    assert not core.matches(flaky, "deploy chart")  # every word must match
    assert [k for k, c in cards.items() if core.matches(c, "chart")] == ["acme/charts#3"]  # its session is "chart bump"
    side = next(s for s in board["unlinked"] if s["name"] == "random question")
    assert core.matches(side, "question") and core.matches(side, "cccc") and not core.matches(side, "flaky")


def test_filter_matches_a_board_issue_on_anything_in_its_subtree_but_not_on_a_hidden_sub_issue(plan, monkeypatch):
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#40", ["acme/tools#41", "acme/infra#7"])  # the flaky deploy, labelled and blocked, two levels down
    core.link("cccc3333", "acme/tools#41")  # "random question", two levels down
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    for query in ("Issue 41", "tools#41", "acme/tools#41", "tools#42", "random question", "fix flaky", "p1", "blocked", "rotated closed"):
        assert [k for k, c in cards.items() if core.matches(c, query)] == ["acme/infra#9"], query
    plan = cards["acme/infra#9"]
    assert not core.matches(plan, "tools#41", hidden={"acme/infra#40"})  # hiding a sub-issue leaves out everything under it too
    assert not core.matches(plan, "tools#42", hidden={"acme/tools#41"}) and core.matches(plan, "tools#42", hidden={"acme/infra#11"})
    # A sub-issue shows no parent line, so its parent doesn't match it: inside acme/infra#9 the title of #9 finds no sub-issue.
    assert not core.matches(tree_card(board, "acme/infra#9", "acme/infra#11"), "untouched") and not core.matches(plan, "rollouts")


def test_tui_slash_filters_board_and_list_then_enter_selects_and_esc_clears(lone_todo):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            all_todo = keys("todo")
            await pilot.press("slash", "escape")  # nothing selected yet: focus still lands on a list
            await pilot.pause()
            assert isinstance(app.focused, tui.ListView)
            await pilot.press("slash")
            await pilot.pause()
            assert app.focused is app.query_one("#filter")
            await pilot.press(*"personal v")  # board keys typed in the box are text, not actions
            await pilot.pause()
            assert app.view == "board"
            await pilot.press("backspace", "backspace")
            await pilot.pause()
            assert keys("todo") == ["card:acme/infra#11"] and keys("blocked") == [] and keys("unlinked") == []
            assert str(app.query_one("#count-todo").content) == "1"
            assert "1 of 6 issues" in str(app.query_one("#status").content)  # the two recently closed ones count: the filter reaches them

            await pilot.press("enter")
            await pilot.pause()
            assert app.focused is app.query_one("#col-todo") and app.current["key"] == "acme/infra#11"

            await pilot.press("v")  # the filter carries over to the list view
            await pilot.pause()
            rows = app.query_one("#col-list").children
            assert [app.item_key(r) for r in rows if not r.disabled] == ["card:acme/infra#11"]

            await pilot.press("slash", "escape")
            await pilot.pause()
            assert app.filter == "" and not app.query_one("#filter").display
            assert app.focused is app.query_one("#col-list")
            await pilot.press("v")
            await pilot.pause()
            assert keys("todo") == all_todo

    asyncio.run(scenario())


def test_tui_a_search_shows_the_board_issue_over_a_deep_match_and_stays_on_while_opening_down_to_it_and_going_back_up(plan):
    from tavla import tui

    core.link("cccc3333", "acme/tools#42")  # three levels down

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def status():
                return str(app.query_one("#status").content)

            await pilot.press("slash", *"tools#42")
            await pilot.pause()
            assert shown(app) == {"todo": ["acme/infra#9"], "progress": [], "blocked": [], "done": [], "unlinked": []}
            assert "1 of 4 issues" in status()  # the search-only card counts: the search reaches it
            await pilot.press("enter")  # to the first match
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#9"
            await pilot.press("enter")  # each level shows only the issue on the way down
            await pilot.pause()
            assert shown(app) == {"todo": ["acme/infra#40"], "progress": [], "blocked": [], "done": []} and "1 of 3 issues" in status()
            await pilot.press("enter")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/tools#41"] and "1 of 1 issue" in status()
            await pilot.press("enter")
            await pilot.pause()
            assert app.current_key() == "card:acme/tools#42"
            await pilot.press("escape", "escape")  # back up, the filter still on
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#40"] and app.filter == "tools#42" and "1 of 3 issues" in status()
            await pilot.press("escape")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#9"] and app.current_key() == "card:acme/infra#9"

            await pilot.press("slash", "escape", "enter")  # cleared, then a search inside acme/infra#9 covers only its subtree
            await pilot.pause()
            await pilot.press("slash", *"flaky")
            await pilot.pause()
            assert shown(app) == {"todo": [], "progress": [], "blocked": [], "done": []} and "0 of 3 issues" in status()
            await pilot.press("backspace", "backspace", "backspace", "backspace", "backspace", *"tools")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#40"]

            # A match on the board issue alone: its sub-issues don't match on their parent, so opening it shows none, and esc goes back.
            await pilot.press("escape", "escape", "slash", *"infra#9", "enter", "enter")
            await pilot.pause()
            assert app.path == ["acme/infra#9"] and shown(app) == {"todo": [], "progress": [], "blocked": [], "done": []}
            await pilot.press("escape")
            await pilot.pause()
            assert app.path == [] and shown(app)["todo"] == ["acme/infra#9"]

    asyncio.run(scenario())


def test_tui_a_search_leaves_out_a_hidden_sub_issue_unless_hidden_issues_are_shown(plan):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("h", "slash", *"acme/infra")
            await pilot.pause()
            assert "2 of 2 issues" in str(app.query_one("#status").content)  # a hidden issue the search can't reach doesn't count
            await pilot.press("escape", "escape")  # the filter cleared, and back on the board
            await pilot.press("H", "slash", *"tools#42")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#9"]
            await pilot.press("enter", "H")
            await pilot.pause()
            assert shown(app)["todo"] == [] and "0 of" in str(app.query_one("#status").content)

    asyncio.run(scenario())


def test_recently_closed_issues_are_search_only_cards_off_the_board():
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    # Assigned to me, or in a backlog project; one closed before the 30 days is left out.
    assert {k for k, c in cards.items() if c["searchOnly"]} == {"acme/infra#20", "me/todo#5"}
    rotated = cards["acme/infra#20"]
    assert (rotated["isOpen"], rotated["status"], rotated["statusColumn"], rotated["sessions"]) == (False, "Closed", "done", [])
    assert core.matches(rotated, "rotated key") and core.matches(cards["me/todo#5"], "todo#5 closed")
    text = core.summary(board, "status")
    assert "Rotated the key" not in text and "Shipped report" not in text and "## Done (0)" in text


def test_finished_issue_with_only_an_old_session_is_search_only(tmp_path):
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    (tmp_path / "jobs" / "ffff6666").mkdir()
    (tmp_path / "jobs" / "ffff6666" / "state.json").write_text(json.dumps({"name": "tidy logs", "state": "done", "intent": "acme/infra#31 tidy", "updatedAt": old}))
    board = core.build_board()
    card = next(c for c in board["cards"] if c["key"] == "acme/infra#31")
    assert card["searchOnly"] and [s["id"] for s in card["sessions"]] == ["ffff6666"]
    assert all(s["id"] != "ffff6666" for s in board["unlinked"])


def test_tui_search_finds_recently_closed_issues_and_starts_a_session_on_one(monkeypatch):
    from tavla import tui

    started = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": started.append(target) or "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            assert keys("done") == [] and str(app.query_one("#count-done").content) == "0"
            await pilot.press("slash", *"rotated")
            await pilot.pause()
            assert keys("done") == ["card:acme/infra#20"] and keys("todo") == []
            await pilot.press("enter")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#20"

            await pilot.press("n")
            await pilot.pause()
            assert not app.screen.query("#to-progress")  # a closed issue has no status to move
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert started == ["https://github.com/acme/infra/issues/20"]

            await pilot.press("slash", "escape")
            await pilot.pause()
            assert keys("done") == []

    asyncio.run(scenario())


def test_toggle_hidden_hides_then_shows_an_issue_and_survives_a_reload():
    assert core.load_hidden() == set()
    assert core.toggle_hidden("acme/infra#11") == {"acme/infra#11"}
    assert core.toggle_hidden("acme/infra#7") == {"acme/infra#11", "acme/infra#7"}
    assert core.toggle_hidden("acme/infra#11") == {"acme/infra#7"}
    assert core.load_hidden() == {"acme/infra#7"}


def test_tui_h_hides_a_card_from_board_and_list_and_shift_h_shows_hidden_ones(lone_todo):
    from tavla import tui

    async def scenario(hidden_at_start):
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys(column):
                return [app.item_key(it) for it in app.query_one(f"#col-{column}").children]

            if hidden_at_start:  # a fresh start reads hidden.json and leaves hidden cards out
                assert "card:acme/infra#11" not in keys("todo") and "1 hidden" in str(app.query_one("#status").content)
                return
            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = keys("todo").index("card:acme/infra#11")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#11"
            await pilot.press("h")
            await pilot.pause()
            assert "card:acme/infra#11" not in keys("todo") and core.load_hidden() == {"acme/infra#11"}
            assert app.current is None or app.current.get("key") != "acme/infra#11"  # the detail follows the highlight
            assert "1 hidden" in str(app.query_one("#status").content)

            await pilot.press("H")
            await pilot.pause()
            item = next(it for it in todo.children if app.item_key(it) == "card:acme/infra#11")
            assert item.has_class("is-hidden")
            await pilot.press("v")
            await pilot.pause()
            row = next(r for r in app.query_one("#col-list").children if app.item_key(r) == "card:acme/infra#11")
            assert row.has_class("is-hidden")
            await pilot.press("H")
            await pilot.pause()
            assert "card:acme/infra#11" not in [app.item_key(r) for r in app.query_one("#col-list").children]
            await pilot.press("v", "H")
            await pilot.pause()

            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = keys("todo").index("card:acme/infra#11")
            await pilot.pause()
            await pilot.press("h")  # unhide
            await pilot.pause()
            assert core.load_hidden() == set()
            assert not next(it for it in todo.children if app.item_key(it) == "card:acme/infra#11").has_class("is-hidden")
            await pilot.press("h", "H")  # hide again, and hidden cards go back out of view
            await pilot.pause()
            assert "card:acme/infra#11" not in keys("todo")

    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_new_unlinked_session_needs_a_prompt_and_links_nothing(monkeypatch):
    calls, cwds = [], []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or cwds.append(cwd) or fake_run(argv))
    assert core.new_unlinked_session("  what is x  ") == "dddd4444"
    assert calls[-1] == ["claude", "--bg", "what is x"] and cwds[-1] == core.SESSION_CWD  # Claude Code names it
    assert core.main(["start", "what", "is", "y", "--name", "side question"]) == 0
    assert calls[-1] == ["claude", "--bg", "--name", "side question", "what is y"]
    assert core.load_links() == {}
    with pytest.raises(ValueError):
        core.new_unlinked_session("  ")


def test_tui_shift_n_and_n_off_a_card_start_an_unlinked_session(monkeypatch):
    from tavla import tui

    started, on_issue = [], []
    monkeypatch.setattr(core, "new_unlinked_session", lambda prompt, name="": started.append(prompt) or "dddd4444")
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": on_issue.append(target) or "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("N")
            await pilot.pause()
            assert isinstance(app.screen, tui.AskPrompt) and not app.screen.query("#to-progress")
            await pilot.press("enter")  # no prompt yet: stays open
            await pilot.pause()
            assert isinstance(app.screen, tui.AskPrompt) and started == []
            await pilot.press(*"what is x", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert started == ["what is x"] and not isinstance(app.screen, tui.AskPrompt)

            unlinked = app.query_one("#col-unlinked")
            unlinked.focus()
            unlinked.index = 0
            await pilot.pause()
            assert "sessions" not in app.current
            await pilot.press("n", *"another", "enter")
            await app.workers.wait_for_complete()
            assert started == ["what is x", "another"] and on_issue == []

    asyncio.run(scenario())


def test_rm_deletes_a_background_session_and_drops_its_links_and_refuses_interactive_ones(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or (f"removed {argv[2]}\n" if argv[:2] in (["claude", "rm"], ["claude", "stop"]) else fake_run(argv)))
    core.link("cccc3333", "acme/infra#9")
    assert core.main(["stop", "cccc3333"]) == 0
    assert calls[-1] == ["claude", "stop", "cccc3333"] and core.load_links() == {"cccc3333": ["acme/infra#9"]}
    assert core.main(["rm", "cccc3333"]) == 0
    assert calls[-1] == ["claude", "rm", "cccc3333"] and core.load_links() == {}
    assert core.main(["rm", "eeee5555"]) == 1
    assert "interactive session" in capsys.readouterr().err and calls[-1][:2] == ["claude", "agents"]


def test_self_flag_links_and_deletes_the_session_the_command_runs_in(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or f"removed {argv[2]}\n")
    monkeypatch.delenv("CLAUDE_JOB_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert core.main(["rm", "--self"]) == 1
    assert "only inside a Claude Code session" in capsys.readouterr().err
    # A background session is its job directory; no `claude agents` call is needed to find it.
    monkeypatch.setenv("CLAUDE_JOB_DIR", str(core.JOBS / "cccc3333"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ffff6666-0000-0000")
    assert core.main(["link", "--self", "acme/infra#9"]) == 0
    assert core.load_links() == {"cccc3333": ["acme/infra#9"]} and calls == []
    assert core.main(["link", "--self"]) == 1 and core.main(["rm", "cccc3333", "--self"]) == 1 and core.main(["rm"]) == 1
    assert core.main(["rm", "--self"]) == 0
    assert calls == [["claude", "rm", "cccc3333"]] and core.load_links() == {}
    # An interactive session has no job directory: it links by its short session id and is not deleted.
    monkeypatch.delenv("CLAUDE_JOB_DIR")
    assert core.main(["link", "--self", "acme/infra#9"]) == 0
    assert core.load_links() == {"ffff6666": ["acme/infra#9"]}
    assert core.main(["rm", "--self"]) == 1
    assert "interactive session" in capsys.readouterr().err and len(calls) == 1


def test_rm_keeps_the_links_when_claude_refuses_to_delete(monkeypatch, capsys):
    def refuse(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            raise RuntimeError("worktree has unpushed commits")
        return fake_run(argv)

    monkeypatch.setattr(core, "run", refuse)
    core.link("cccc3333", "acme/infra#9")
    assert core.main(["rm", "cccc3333"]) == 1
    assert "unpushed commits" in capsys.readouterr().err and core.load_links() == {"cccc3333": ["acme/infra#9"]}


def test_tui_ctrl_x_stops_or_deletes_the_selected_session(monkeypatch):
    from tavla import tui

    done = []
    monkeypatch.setattr(core, "stop_session", lambda sid: done.append(("stop", sid)) or "")
    monkeypatch.setattr(core, "delete_session", lambda sid: done.append(("delete", sid)) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            unlinked = app.query_one("#col-unlinked")
            unlinked.focus()
            unlinked.index = 0
            await pilot.pause()
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert isinstance(app.screen, tui.StopOrDelete)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, tui.StopOrDelete) and done == []
            await pilot.press("ctrl+x", "s")
            await app.workers.wait_for_complete()
            await pilot.press("ctrl+x", "d")
            await app.workers.wait_for_complete()
            assert done == [("stop", "cccc3333"), ("delete", "cccc3333")]

            # A card with one session acts on it; the dialog's own keys don't reach the board.
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert app.screen.sess["id"] == "aaaa1111"
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, tui.StopOrDelete)
            await pilot.press("escape")

    asyncio.run(scenario())


def test_tui_names_the_terminal_tab_while_running_and_restores_it(monkeypatch):
    import io

    from tavla import tui

    out = io.StringIO()
    seen = []
    monkeypatch.setattr(tui.BoardApp, "run", lambda self: seen.append(out.getvalue()))
    tui.run(out)
    assert seen == ["\x1b[22;1t\x1b]1;Tavla\x07"]
    assert out.getvalue().endswith("\x1b[23;1t")
    # Ghostty names a tab after the window title.
    monkeypatch.setattr(core, "TERMINAL", "ghostty")
    out = io.StringIO()
    tui.run(out)
    assert seen[-1] == "\x1b[22;2t\x1b]2;Tavla\x07" and out.getvalue().endswith("\x1b[23;2t")


def test_tui_deleting_the_selected_session_drops_it_from_the_detail_panel(monkeypatch):
    import shutil

    from tavla import tui

    def delete(sid):
        shutil.rmtree(core.JOBS / sid)
        return f"removed {sid}"

    monkeypatch.setattr(core, "delete_session", delete)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def panel():
                return [it.sess["id"] for it in app.query_one("#sessions").children]

            async def select(key):
                lv, i = next((lv, i) for lv in app.query(".col ListView").results(tui.CardList) for i, it in enumerate(lv.children) if app.item_key(it) == key)
                lv.focus()
                lv.index = i
                await pilot.pause()

            # An unlinked session, and a card on the board only through its session's PR.
            for key, sid in [("sess:cccc3333", "cccc3333"), ("card:acme/charts#3", "bbbb2222")]:
                await select(key)
                assert panel() == [sid]
                app.stop_or_delete(app.focused_session(), "delete")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert sid not in panel() and app.current_key() != key
                assert app.current_key() == app.item_key(app.focused.highlighted_child)  # the detail follows the cursor

    asyncio.run(scenario())


def test_tui_refresh_asked_for_mid_load_runs_after_it(monkeypatch):
    from tavla import tui

    builds = []
    real = core.build_board
    monkeypatch.setattr(core, "build_board", lambda force=False: builds.append(force) or real(force))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            builds.clear()
            app.loading = True  # a load is under way
            app.action_refresh()
            app.action_refresh(True)
            assert builds == []
            await app.apply(app.data)  # that load lands
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert builds == [True] and not app.loading and app.refresh_queued is None

    asyncio.run(scenario())


def test_tui_new_session_refreshes_before_moving_the_issue_to_in_progress(lone_todo, monkeypatch):
    from tavla import tui

    order = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": "dddd4444")
    monkeypatch.setattr(core, "start_progress", lambda card: order.append("progress") or True)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            monkeypatch.setattr(app, "action_refresh", lambda force=False: order.append("refresh"))
            card = next(c for c in app.data["cards"] if c["key"] == "acme/infra#11")
            app.start_session(card, "go", progress=True)
            await app.workers.wait_for_complete()
            assert order == ["refresh", "progress", "refresh"]

    asyncio.run(scenario())


def test_tui_prompt_box_moves_by_word_and_edits_in_external_editor(tmp_path, monkeypatch):
    import contextlib

    from tavla import tui

    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\nprintf "first line\\nsecond line\\n" > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("VISUAL", str(editor))
    answers = []

    class Host(tui.App):
        def on_mount(self) -> None:
            self.push_screen(tui.AskPrompt("New background session"), answers.append)

    async def scenario():
        app = Host()
        async with app.run_test() as pilot:
            app.suspend = contextlib.nullcontext  # the headless driver cannot hand the terminal over
            box = app.screen.query_one("#prompt", tui.PromptArea)
            box.focus()
            await pilot.press(*"fix the deploy")
            await pilot.press("alt+left")
            assert box.cursor_location == (0, 8)
            await pilot.press("alt+left", "alt+shift+right")
            assert box.selected_text == "the"
            await pilot.press("alt+up")
            assert box.cursor_location == (0, 0)
            await pilot.press("ctrl+g")
            await pilot.pause()
            assert box.text == "first line\nsecond line"  # the editor's trailing newline is dropped
            assert box.cursor_location == (1, 11)
            await pilot.press("enter")
            await pilot.pause()

    asyncio.run(scenario())
    assert answers == [("first line\nsecond line", False, False)]


def test_tui_one_line_fields_move_by_word():
    from tavla import tui

    class Host(tui.App):
        def compose(self):
            yield tui.WordInput(value="owner/repo issue title")

    async def scenario():
        app = Host()
        async with app.run_test() as pilot:
            field = app.query_one(tui.WordInput)
            field.focus()
            field.cursor_position = len(field.value)
            await pilot.press("alt+left")
            assert field.cursor_position == len("owner/repo issue ")
            await pilot.press("alt+shift+left")
            assert field.selected_text == "issue "

    asyncio.run(scenario())


def test_config_file_sets_projects_issue_repos_session_dir_and_theme(monkeypatch):
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text(
        'session_dir = "~/somewhere"\ntheme = "nord"\n\n'
        '[[projects]]\nowner = "octo"\nnumber = 4\nbacklog = true\n\n[[projects]]\nowner = "octo-org"\nnumber = 9\n\n'
        '[[issue_repos]]\nrepo = "octo/todo"\nlabel = "Mine"\n\n[[issue_repos]]\nrepo = "octo-org/tracker"\n'
    )
    core.load_config()
    assert core.PROJECTS == [{"owner": "octo", "number": "4", "is_backlog": True}, {"owner": "octo-org", "number": "9", "is_backlog": False}]
    assert core.ISSUE_REPOS == [("octo/todo", "Mine"), ("octo-org/tracker", "octo-org/tracker")]
    assert core.SESSION_CWD == core.Path.home() / "somewhere" and core.THEME == "nord"


def test_finished_unlinked_sessions_stay_listed_for_the_configured_number_of_days():
    def age(days):
        st = {**JOBS["cccc3333"], "updatedAt": (datetime.now(UTC) - timedelta(days=days)).isoformat()}
        (core.JOBS / "cccc3333" / "state.json").write_text(json.dumps(st))
        return [s["id"] for s in core.build_board()["unlinked"]]

    assert age(9) == ["cccc3333"] and age(11) == []  # 10 days without a config file
    core.CONFIG.mkdir(parents=True, exist_ok=True)
    (core.CONFIG / "config.toml").write_text("unlinked_days = 0.5\n")
    core.load_config()
    assert age(0.4) == ["cccc3333"] and age(1) == []
    (core.CONFIG / "config.toml").write_text('unlinked_days = "soon"\n')
    with pytest.raises(ValueError, match="unlinked_days must be a number of days"):
        core.load_config()


def test_config_file_with_a_broken_entry_is_reported_with_its_path(capsys):
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text('[[issue_repos]]\nrepo = "not-a-repo"\n')
    assert core.main(["dump"]) == 1
    err = capsys.readouterr().err
    assert "config.toml" in err and "owner/repo" in err


def test_without_a_config_the_board_shows_assigned_and_linked_issues_and_reads_no_project(monkeypatch):
    monkeypatch.setattr(core, "PROJECTS", [])
    monkeypatch.setattr(core, "ISSUE_REPOS", [])
    core.load_config()  # no config.toml: the defaults stay
    board = core.build_board(force=True)
    assert {"acme/infra#7", "acme/infra#9"} <= {c["key"] for c in board["cards"]}
    assert not [c for c in GRAPHQL_CALLS if c.startswith("project")] and not board["errors"]
    assert core.main(["create", "A title"]) == 1


def test_tui_new_issue_without_a_configured_repo_says_where_to_add_one(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "ISSUE_REPOS", [])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("i")
            await pilot.pause()
            assert not isinstance(app.screen, tui.NewIssue)
            assert any("issue_repos" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def delete_job(monkeypatch, jid, session_id):
    """Give the job a session id, then make `claude rm` remove its directory as the real one does."""
    import shutil

    state = core.JOBS / jid / "state.json"
    state.write_text(json.dumps({**json.loads(state.read_text()), "sessionId": session_id}))

    def run(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "rm"]:
            shutil.rmtree(core.JOBS / argv[2])
            return f"removed {argv[2]}\n"
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", run)


def test_deleted_session_stays_on_its_card_and_resumes_under_the_same_id(monkeypatch, capsys):
    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [s["id"] for s in card["sessions"]] == ["cccc3333"] and card["pastSessions"] == []
    core.delete_session("cccc3333")
    assert core.load_links() == {}
    board = core.build_board()
    card = next(c for c in board["cards"] if c["key"] == "acme/infra#9")
    assert card["sessions"] == [] and card["sessionColumn"] == "backlog"  # a deleted session places no card
    [past] = card["pastSessions"]
    assert (past["id"], past["name"], past["state"], past["isPast"], past["result"]) == ("cccc3333", "random question", "deleted", True, "x is y")
    assert core.matches(card, "random question")
    assert all(s["id"] != "cccc3333" for s in board["unlinked"])

    assert core.main(["resume", "cccc"]) == 0
    assert RESUMED == [{"argv": ["claude", "--bg", "--name", "random question", "--resume", "cccc3333-aaaa-bbbb"], "cwd": core.SESSION_CWD}]
    assert core.load_links() == {"cccc3333": ["acme/infra#9"]}  # back on its card once it is listed again
    assert "Resumed cccc3333" in capsys.readouterr().out
    assert core.main(["resume", "nope"]) == 1 and "no recorded session" in capsys.readouterr().err


def test_resume_leaves_a_session_that_is_still_listed_alone():
    state = core.JOBS / "aaaa1111" / "state.json"
    state.write_text(json.dumps({**JOBS["aaaa1111"], "sessionId": "aaaa1111-x"}))
    core.build_board()
    assert core.resume_session("aaaa1111")["id"] == "aaaa1111" and RESUMED == []


def test_session_deleting_itself_before_any_board_saw_it_is_still_recorded(monkeypatch):
    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    core.delete_session("cccc3333")
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["sessionId"], s["name"]) for s in card["pastSessions"]] == [("cccc3333", "cccc3333-aaaa-bbbb", "random question")]


def test_sessions_deleted_before_history_existed_are_found_through_their_links_and_transcripts(tmp_path):
    project = core.TRANSCRIPTS / "-w-notes"
    project.mkdir(parents=True)
    rows = [{"type": "agent-name", "agentName": "old digging"}, "not an object", {"type": "user", "cwd": str(tmp_path)}]
    (project / "ffff6666-1111-2222.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n{broken\n")
    core.save_links({"ffff6666": ["acme/infra#9"], "99990000": ["acme/infra#9"]})  # the second has no conversation left
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["sessionId"], s["name"], s["cwd"]) for s in card["pastSessions"]] == [("ffff6666", "ffff6666-1111-2222", "old digging", str(tmp_path))]
    assert core.resume_session("ffff6666")["cwd"] == str(tmp_path) and RESUMED[0]["cwd"] == tmp_path
    (project / "ffff6666-1111-2222.jsonl").unlink()
    core.build_board()  # read once: the record, not the file, carries it from here on
    assert set(core.load_history()) >= {"ffff6666", "99990000"}


def test_ended_interactive_session_is_not_past_while_claude_agents_fails(monkeypatch):
    core.link("eeee5555", "acme/infra#9")
    core.build_board()

    def run(argv, timeout=60, cwd=None):
        if argv[:2] == ["claude", "agents"]:
            raise RuntimeError("claude: not found")
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", run)
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert card["pastSessions"] == []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: "[]" if argv[:2] == ["claude", "agents"] else fake_run(argv, timeout, cwd))
    card = next(c for c in core.build_board()["cards"] if c["key"] == "acme/infra#9")
    assert [(s["id"], s["state"]) for s in card["pastSessions"]] == [("eeee5555", "ended")]


def test_tui_deleted_sessions_come_last_under_a_divider_and_enter_resumes_and_attaches(monkeypatch):
    from tavla import tui

    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#7")
    core.build_board()
    core.delete_session("cccc3333")
    attached, stopped = [], []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append((sid, title, cwd)) or "")
    monkeypatch.setattr(core, "stop_session", lambda sid: stopped.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            rows = list(app.query_one("#sessions").children)
            assert [type(r).__name__ for r in rows] == ["SessDetailRow", "Divider", "SessDetailRow"]
            assert rows[0].sess["id"] == "aaaa1111" and rows[2].sess["id"] == "cccc3333" and rows[2].has_class("is-past")
            assert str(app.query_one("#count-sessions").render()) == "1"  # live sessions only
            assert rows[1].region.y - rows[0].region.y == 2  # a blank line sets the divider off from the live sessions
            await pilot.press("enter", "down")  # into the sessions, over the divider
            await pilot.pause()
            assert app.query_one("#sessions").highlighted_child is rows[2]
            # Only enter acts on a deleted session.
            await pilot.press("ctrl+x")
            await pilot.pause()
            assert not isinstance(app.screen, tui.StopOrDelete) and any("enter resumes it" in str(n.message) for n in app._notifications)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [r["argv"][-1] for r in RESUMED] == ["cccc3333-aaaa-bbbb"] and stopped == []
            assert attached == [("cccc3333", "random question", str(core.SESSION_CWD))]
            assert core.load_links()["cccc3333"] == ["acme/infra#7"]

    asyncio.run(scenario())


def test_tui_enter_on_a_card_with_only_deleted_sessions_lands_on_the_first_of_them(lone_todo, monkeypatch):
    from tavla import tui

    delete_job(monkeypatch, "cccc3333", "cccc3333-aaaa-bbbb")
    core.link("cccc3333", "acme/infra#9")
    core.build_board()
    core.delete_session("cccc3333")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = next(i for i, it in enumerate(todo.children) if getattr(it, "card", {}).get("key") == "acme/infra#9")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            sessions = app.query_one("#sessions")
            assert app.focused is sessions and sessions.highlighted_child.sess["id"] == "cccc3333"
            assert sessions.children[0].region.y == sessions.region.y  # no blank line above a divider that comes first

    asyncio.run(scenario())


def test_cards_carry_their_parent_issue_and_a_filter_matches_it():
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    flaky = cards["acme/infra#7"]
    assert flaky["parent"] == {"key": "acme/platform#2", "title": "Reliable rollouts", "url": "https://github.com/acme/platform/issues/2", "isOpen": True, "subIssues": {"total": 4, "completed": 1}}
    assert cards["acme/charts#3"]["parent"] is None
    for query in ("rollouts", "platform#2", "acme/platform#2", "flaky reliable"):
        assert core.matches(flaky, query), query
    assert [k for k, c in cards.items() if not c["searchOnly"] and core.matches(c, "reliable rollouts")] == ["acme/infra#7"]


def test_tui_a_board_issue_names_its_parent_plainly_on_its_card_and_list_row():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            parent = app.query_one("#col-blocked CardItem .card-parent")
            assert str(parent.content) == "↳ platform #2 Reliable rollouts"  # no number, no colour of its own
            todo = {c.card["key"]: c for c in app.query("#col-todo CardItem")}
            assert sorted(todo) == ["acme/charts#3", "acme/infra#9"]  # acme/infra#11 shows only inside acme/infra#9
            assert not todo["acme/infra#9"].query(".card-parent") and not todo["acme/charts#3"].query(".card-parent")
            await pilot.press("v")
            await pilot.pause()
            rows = {r.card["key"]: r for r in app.query(tui.CardRow)}
            assert str(rows["acme/infra#7"].query_one(".c-parent").content) == "↳ platform #2 Reliable rollouts"
            assert str(rows["acme/charts#3"].query_one(".c-parent").render()) == ""
            await pilot.press("g", "g")  # two groupings, by issue status and by session state
            await pilot.pause()
            assert app.grouping == "status"

    asyncio.run(scenario())


def drawn_colour(widget, text: str) -> str | None:
    """The colour a widget draws the first piece of its text containing `text` in, as the terminal gets it."""
    for y in range(widget.region.height):
        for seg in widget.render_line(y):
            if text in seg.text and seg.style and seg.style.color and seg.style.color.triplet:
                return seg.style.color.triplet.hex
    return None


@pytest.mark.parametrize(("theme", "merged", "selected_darker"), [("tavla", "#a371f7", False), ("solarized-light", "#6c71c4", True)])
def test_tui_merged_colour_and_the_selected_card_suit_a_dark_or_light_theme(lone_todo, monkeypatch, theme, merged, selected_darker):
    from textual.color import Color

    from tavla import tui

    monkeypatch.setattr(core, "THEME", theme)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            cards = {c.card["key"]: c for c in app.query(tui.CardItem)}
            assert drawn_colour(cards["acme/charts#3"].query_one(".card-meta"), "⎇") == merged
            col = app.query_one("#col-todo", tui.CardList)
            col.focus()
            await pilot.press("down", "down")  # past the session card onto acme/infra#9
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            surface = Color.parse(app.get_css_variables()["surface"])
            selected, other = cards["acme/infra#9"].styles.background, cards["acme/infra#11"].styles.background
            assert other == surface
            assert (selected.brightness < surface.brightness) == selected_darker and selected != surface
            await pilot.press("up")  # the session card selected still stands out from one that isn't
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            assert cards["acme/charts#3"].styles.background != cards["acme/infra#7"].styles.background
            await pilot.press("v")  # the list view's selected row, once the focus is in the sessions panel
            await pilot.pause()
            app.query_one("#sessions", tui.CardList).focus()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            row = app.query_one("#col-list", tui.CardList).highlighted_child
            assert isinstance(row, tui.CardRow) and (row.styles.background.brightness < surface.brightness) == selected_darker and row.styles.background != surface

    asyncio.run(scenario())


def test_tui_session_cards_are_tinted_green_not_in_the_blue_of_a_selection_under_a_light_theme(monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "THEME", "solarized-light")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for item in [*app.query(tui.CardItem).filter(".has-session"), *app.query(tui.SessItem)]:
                bg = item.styles.background
                assert bg.b < min(bg.r, bg.g), item  # a yellow-green tint, not blue

    asyncio.run(scenario())


def test_tui_picking_a_light_theme_with_ctrl_p_recolours_the_board_without_asking_github_or_claude(monkeypatch):
    from contextlib import suppress

    from textual.css.query import NoMatches

    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            calls = []
            monkeypatch.setattr(core, "run", lambda *a, **k: calls.append(a))
            monkeypatch.setattr(core, "graphql", lambda *a, **k: calls.append(a))
            col = app.query_one("#col-todo", tui.CardList)
            col.focus()
            await pilot.press("down", "down")
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#9"

            def merged():
                return drawn_colour(next(c for c in app.query(tui.CardItem) if c.card["key"] == "acme/charts#3").query_one(".card-meta"), "⎇")

            assert merged() == "#a371f7"

            async def until(done):
                for _ in range(100):
                    await app.workers.wait_for_complete()
                    await pilot.pause(0.05)
                    with suppress(NoMatches):  # the palette is not up yet
                        if done():
                            return
                raise AssertionError("timed out")

            await pilot.press("ctrl+p", *"theme")
            await until(lambda: "Change the current theme" in str(app.screen.query_one("CommandList").get_option_at_index(0).prompt))
            await pilot.press("enter", *"solarized-light")
            await until(lambda: str(app.screen.query_one("CommandList").get_option_at_index(0).prompt) == "solarized-light")
            await pilot.press("enter")
            await until(lambda: app.theme == "solarized-light" and app.screen.id == "_default")
            assert merged() == "#6c71c4"
            assert app.current_key() == "card:acme/infra#9" and app.view == "board"
            assert calls == []

    asyncio.run(scenario())


def test_metadata_cached_without_a_parent_is_fetched_again_at_once():
    core.build_board()
    cache_file = core.CONFIG / "meta-cache.json"
    cache = json.loads(cache_file.read_text())
    del cache["acme/infra#7"]["info"]["parent"]  # as a version before parents wrote it
    cache_file.write_text(json.dumps(cache))
    GRAPHQL_CALLS.clear()
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert GRAPHQL_CALLS.count("refs") == 1 and cards["acme/infra#7"]["parent"]["key"] == "acme/platform#2"
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert "refs" not in GRAPHQL_CALLS  # and then it is cached like the rest


# --- sub-issues ------------------------------------------------------------------


def tree(card):
    """A card's subtree as (key, status, [subtree]) for comparing."""
    return [(c["key"], c["status"], tree(c)) for c in card["subtree"]]


@pytest.fixture
def plan(monkeypatch):
    """acme/infra#9 is a plan three levels deep: someone else's task, a closed one, and one in another repository."""
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#9", ["acme/infra#11", "acme/infra#40", "acme/infra#20"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#40", ["acme/tools#41"])
    monkeypatch.setitem(SUB_ISSUES, "acme/tools#41", ["acme/tools#42"])
    monkeypatch.setitem(ASSIGNEES, "acme/infra#40", ["octocat"])


def test_a_board_issue_carries_its_whole_subtree_and_its_sub_issues_are_not_board_issues(plan):
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    assert tree(cards["acme/infra#9"]) == [
        ("acme/infra#11", "Todo", []),  # mine and on the board too
        ("acme/infra#40", "", [("acme/tools#41", "", [("acme/tools#42", "", [])])]),  # someone else's, in another repository, three levels down
        ("acme/infra#20", "Closed", []),
    ]
    assert cards["acme/infra#9"]["subtree"][1]["assignees"] == ["octocat"]
    assert cards["acme/infra#9"]["subtree"][2]["statusColumn"] == "done"
    assert {k for k, c in cards.items() if c["isBoardIssue"]} == {"acme/infra#9", "acme/infra#7", "acme/charts#3"}
    assert not cards["acme/infra#9"]["subtree"][0]["isBoardIssue"]


def test_the_board_lists_only_board_issues_and_a_session_on_a_sub_issue_is_not_unlinked(plan):
    core.link("cccc3333", "acme/tools#42")  # three levels down
    board = core.build_board()
    assert sorted(c["key"] for c in board["cards"] if not c["searchOnly"]) == ["acme/charts#3", "acme/infra#7", "acme/infra#9"]
    assert "acme/infra#20" not in [c["key"] for c in board["cards"]]  # closed and under a board issue: only inside it
    assert "cccc3333" not in [s["id"] for s in board["unlinked"]]
    deep = tree_card(board, "acme/infra#9", "acme/infra#40", "acme/tools#41", "acme/tools#42")
    assert [s["id"] for s in deep["sessions"]] == ["cccc3333"]


def tree_card(board, *keys):
    """The card at a path of keys, from a card of the board down through the subtrees."""
    cards = board["cards"]
    for key in keys:
        card = next(c for c in cards if c["key"] == key)
        cards = card["subtree"]
    return card


def test_dump_indents_sub_issues_under_their_board_issue_and_json_nests_them(plan, capsys):
    assert core.main(["dump"]) == 0
    out = capsys.readouterr().out
    assert "## Todo (2)\n- acme/charts#3 Upgrade chart [~ 1s/1 live]\n  - bbbb2222 working" in out
    assert (
        "\n- acme/infra#9 Assigned but untouched\n  - acme/infra#11 Personal todo [Todo]\n  - acme/infra#40 Issue 40\n    - acme/tools#41 Issue 41\n      - acme/tools#42 Issue 42\n  - acme/infra#20 Rotated the key [Closed]\n"
        in out
    )
    assert "\n- acme/infra#11" not in out  # only inside its board issue
    assert core.main(["json"]) == 0
    cards = {c["key"]: c for c in json.loads(capsys.readouterr().out)["cards"]}
    assert cards["acme/infra#9"]["isBoardIssue"] and tree(cards["acme/infra#9"])[1] == ("acme/infra#40", "", [("acme/tools#41", "", [("acme/tools#42", "", [])])])
    assert "acme/infra#11" not in cards and cards["acme/infra#9"]["subtree"][0]["isBoardIssue"] is False  # only inside its board issue


def add_job(jid, state):
    (core.JOBS / jid).mkdir()
    (core.JOBS / jid / "state.json").write_text(json.dumps({"updatedAt": NOW, **state}))


@pytest.fixture
def deep_work(plan, monkeypatch):
    """A session that needs you, three levels under acme/infra#9, with one PR closing two of the sub-issues it works on."""
    monkeypatch.setitem(PULLS, "acme/tools#60", {"state": "OPEN", "closes": ["acme/tools#41", "acme/tools#42"]})
    add_job("gggg7777", {"name": "deep work", "state": "needs_input", "intent": "go", "children": [{"kind": "pr", "href": "https://github.com/acme/tools/pull/60"}]})


def test_a_card_rolls_up_the_sessions_prs_and_done_count_of_its_whole_subtree(deep_work, capsys):
    core.link("cccc3333", "acme/infra#9")
    core.link("cccc3333", "acme/tools#42")  # on the issue and on one in its subtree
    board = core.build_board()
    nine = tree_card(board, "acme/infra#9")
    forty, forty_one = tree_card(board, "acme/infra#9", "acme/infra#40"), tree_card(board, "acme/infra#9", "acme/infra#40", "acme/tools#41")
    assert [c["rollup"]["sessionColumn"] for c in (nine, forty, forty_one)] == ["needs", "needs", "needs"]
    assert [s["id"] for s in nine["sessions"]] == ["cccc3333"] and nine["sessionColumn"] == "idle"  # its own sessions stay its own
    assert nine["rollup"]["sessions"] == ["cccc3333", "gggg7777"]  # direct first, each once
    assert [p["key"] for p in nine["rollup"]["prs"]] == [p["key"] for p in forty["rollup"]["prs"]] == ["acme/tools#60"]  # closes two, counted once
    # Every issue in the subtree: #11, #40, #41, #42 and the closed #20.
    assert nine["rollup"]["subIssues"] == {"total": 5, "completed": 1} and forty["rollup"]["subIssues"] == {"total": 2, "completed": 0}
    assert core.main(["dump"]) == 0
    assert "\n- acme/infra#9 Issue 9 [! 2s/1 live]\n  - cccc3333 done" in capsys.readouterr().out
    assert "\n- acme/infra#9 Issue 9" in core.summary(board, "session").split("## Idle")[0]  # Active by the session under it
    assert core.main(["json"]) == 0
    card = next(c for c in json.loads(capsys.readouterr().out)["cards"] if c["key"] == "acme/infra#9")
    assert [s["id"] for s in card["sessions"]] == ["cccc3333"] and card["rollup"]["sessions"] == ["cccc3333", "gggg7777"]


def test_a_hidden_sub_issue_leaves_the_session_and_pr_roll_up_and_still_counts_as_done_or_not(deep_work):
    core.toggle_hidden("acme/tools#41")  # and with it #42 below
    board = core.build_board()
    nine, forty = tree_card(board, "acme/infra#9"), tree_card(board, "acme/infra#9", "acme/infra#40")
    assert (nine["rollup"]["sessionColumn"], nine["rollup"]["sessions"], nine["rollup"]["prs"]) == ("backlog", [], [])
    assert (forty["rollup"]["sessionColumn"], forty["rollup"]["prs"]) == ("backlog", [])
    assert nine["rollup"]["subIssues"] == {"total": 5, "completed": 1}
    assert tree_card(board, "acme/infra#9", "acme/infra#40", "acme/tools#41")["rollup"]["sessionColumn"] == "needs"  # its own still says so


def test_a_finished_board_issue_stays_on_the_board_while_a_session_in_its_subtree_is_live(monkeypatch):
    # The closed acme/infra#20 has a task with a step under it, and the step has a session that needs you.
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#20", ["acme/infra#33"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#33", ["acme/infra#34"])
    monkeypatch.setitem(PARENTS, "acme/infra#33", parent_node("acme/infra", 20, "Rotated the key"))
    monkeypatch.setitem(PARENTS, "acme/infra#34", parent_node("acme/infra", 33, "Rotate it"))
    core.link("cccc3333", "acme/infra#34")
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    assert not cards["acme/infra#20"]["searchOnly"] and cards["acme/infra#20"]["isBoardIssue"] and "acme/infra#34" not in cards
    assert [s["id"] for s in tree_card(board, "acme/infra#20", "acme/infra#33", "acme/infra#34")["sessions"]] == ["cccc3333"]
    assert "## Done (1)\n- acme/infra#20 Rotated the key [1s]" in core.summary(board, "status")
    assert {k for k, c in cards.items() if c["searchOnly"]} == {"me/todo#5"}  # a finished issue with nothing under it is still off the board
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert GRAPHQL_CALLS == []


def test_a_finished_board_issue_stays_on_the_board_while_a_session_three_levels_under_it_is_live(monkeypatch):
    # Neither issue between the closed acme/infra#20 and the step with the session is a card, so tavla climbs through them.
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#20", ["acme/infra#33"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#33", ["acme/infra#34"])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#34", ["acme/infra#35"])
    monkeypatch.setitem(PARENTS, "acme/infra#33", parent_node("acme/infra", 20, "Rotated the key"))
    monkeypatch.setitem(PARENTS, "acme/infra#34", parent_node("acme/infra", 33, "Rotate it"))
    monkeypatch.setitem(PARENTS, "acme/infra#35", parent_node("acme/infra", 34, "Rotate it in staging"))
    core.link("cccc3333", "acme/infra#35")
    board = core.build_board()
    cards = {c["key"]: c for c in board["cards"]}
    assert not cards["acme/infra#20"]["searchOnly"] and cards["acme/infra#20"]["isBoardIssue"] and "acme/infra#35" not in cards
    assert [s["id"] for s in tree_card(board, "acme/infra#20", "acme/infra#33", "acme/infra#34", "acme/infra#35")["sessions"]] == ["cccc3333"]
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert GRAPHQL_CALLS == []


def card_text(app, key):
    """The text of a card's lines on the board, or of its cells in the list view."""
    for it in app.query("CardItem, CardRow"):
        if it.card["key"] == key:
            return "  ".join(str(lb.render()) for lb in it.query("Label"))
    raise AssertionError(f"{key} is not drawn")


def test_tui_a_card_shows_a_session_two_levels_down_sorts_first_and_lists_it_under_a_sub_issues_divider(deep_work, monkeypatch):
    from tavla import tui

    attached = []
    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": attached.append(sid) or "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            assert shown(app)["todo"][:2] == ["acme/infra#9", "acme/charts#3"]  # needs you, before the working one
            text = card_text(app, "acme/infra#9")
            assert "● needs you" in text and "⎇ 1 PR" in text and "☑ 1/5" in text
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("space")
            await pilot.pause()
            sessions = app.query_one("#sessions")
            rows = list(sessions.children)
            assert [type(r).__name__ for r in rows] == ["Divider", "SessDetailRow"]
            assert "  ".join(str(lb.render()) for lb in rows[0].query("Label")) == "Sub-issues  1"
            assert "tools #41 +1 deep work" in "  ".join(str(lb.render()) for lb in rows[1].query("Label"))  # on two sub-issues: the first and how many more
            assert str(app.query_one("#count-sessions").render()) == "1"
            assert app.focused is sessions and sessions.highlighted_child is rows[1]
            await pilot.press("ctrl+x")  # the session keys act on it as on any live session
            await pilot.pause()
            assert isinstance(app.screen, tui.StopOrDelete)
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert attached == ["gggg7777"]
            await pilot.press("escape", "v")  # the list view shows the same roll-up
            await pilot.pause()
            text = card_text(app, "acme/infra#9")
            assert "● needs you" in text and "⎇ 1 PR" in text and "☑ 1/5" in text

    asyncio.run(scenario())


def test_tui_every_card_on_the_way_down_shows_the_session_and_hiding_a_sub_issue_silences_it(deep_work):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#40", "acme/infra#11"] and "● needs you" in card_text(app, "acme/infra#40")
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("h")  # hide it, and with it the session under it
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            text = card_text(app, "acme/infra#9")
            assert "needs you" not in text and "PR" not in text and "☑ 1/5" in text  # still counted as not done

    asyncio.run(scenario())


def test_sub_issues_github_does_not_return_are_skipped_with_a_line_in_the_errors(plan, monkeypatch):
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#40", ["acme/tools#41", None, "omitted", "acme/tools#43"])  # two hidden from me, one deleted
    UNREADABLE.add("acme/tools#43")
    monkeypatch.setitem(SUB_ISSUES, "acme/tools#42", [f"acme/tools#{n}" for n in range(100, 201)])  # one more than a page
    board = core.build_board()
    deep = board["cards"][[c["key"] for c in board["cards"]].index("acme/infra#9")]["subtree"][1]
    assert [c["key"] for c in deep["subtree"]] == ["acme/tools#41"]
    assert len(deep["subtree"][0]["subtree"][0]["subtree"]) == 100
    expected = [
        "acme/infra#40: 2 sub-issue(s) not readable, skipped",
        "acme/tools#43: sub-issue of acme/infra#40 not readable, skipped",
        "acme/tools#42: only the first 100 sub-issues are read, 1 more are not shown",
    ]
    assert [e for e in board["errors"] if "sub-issue" in e] == expected
    GRAPHQL_CALLS.clear()
    again = core.build_board()  # from the cache: no call, and the same lines
    assert GRAPHQL_CALLS == [] and [e for e in again["errors"] if "sub-issue" in e] == expected


def test_the_tree_stops_at_githubs_eight_levels_and_never_nests_an_issue_inside_itself(monkeypatch, capsys):
    chain = [f"acme/deep#{n}" for n in range(1, 11)]  # deeper than GitHub allows, as a stale cache could make it look
    for parent, sub in zip(["acme/infra#9", *chain], chain):
        monkeypatch.setitem(SUB_ISSUES, parent, [sub])
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/loop#1"])
    monkeypatch.setitem(SUB_ISSUES, "acme/loop#1", ["acme/loop#2"])
    monkeypatch.setitem(SUB_ISSUES, "acme/loop#2", ["acme/loop#1"])  # two issues listing each other
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    assert core.main(["json"]) == 0  # nothing nests in itself, or the JSON could not be written
    cards = {c["key"]: c for c in json.loads(capsys.readouterr().out)["cards"]}
    assert tree(cards["acme/infra#7"]) == [("acme/loop#1", "", [("acme/loop#2", "", [])])]
    level, depth = cards["acme/infra#9"], 0
    while level["subtree"] and level["subtree"][-1]["key"].startswith("acme/deep"):
        level, depth = level["subtree"][-1], depth + 1
    assert (level["key"], depth) == ("acme/deep#8", 8)
    asked = " ".join(queries)
    assert 'name: "deep") { issueOrPullRequest(number: 8)' in asked and 'name: "deep") { issueOrPullRequest(number: 9)' not in asked


def test_the_tree_costs_no_call_on_a_routine_refresh_and_is_built_from_the_cache_when_github_is_out(plan, monkeypatch):
    first = core.build_board()
    GRAPHQL_CALLS.clear()
    warm = core.build_board()
    assert GRAPHQL_CALLS == []  # the subtree adds no call to a routine refresh

    def trees(board):
        return {c["key"]: tree(c) for c in board["cards"]}, {c["key"] for c in board["cards"] if c["isBoardIssue"]}

    assert trees(warm) == trees(first)
    assert trees(core.cached_board()) == trees(first)  # at startup
    (core.CONFIG / "backoff.json").write_text(json.dumps({"until": 4_000_000_000}))
    monkeypatch.setattr(core, "graphql", lambda *a, **k: pytest.fail("GitHub asked while rate limited"))
    paused = core.build_board()
    assert paused["isOffline"] and trees(paused) == trees(first)


async def select_card(app, pilot, key):
    """Focus the board list holding the card and move its cursor there."""
    from tavla import tui

    await pilot.pause()
    for lv in app.query("#columns ListView").results(tui.CardList):
        for i, it in enumerate(lv.children):
            if getattr(it, "card", {}).get("key") == key:
                lv.focus()
                lv.index = i
                await pilot.pause()
                return
    raise AssertionError(f"{key} is not on the board")


def shown(app):
    """The cards drawn in each board column, by column id."""
    from tavla import tui

    return {lv.id.removeprefix("col-"): [it.card["key"] if hasattr(it, "card") else it.sess["id"] for it in lv.children if not it.disabled] for lv in app.query(".col ListView").results(tui.CardList)}


def test_tui_enter_opens_an_issue_as_a_board_of_its_sub_issues_and_esc_goes_back_up(plan):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            board = shown(app)
            assert "acme/infra#9" in board["todo"] and board["unlinked"] == ["cccc3333"]
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            # Its direct sub-issues in the same columns, the closed one in Done; unlinked sessions stay on the board.
            # Sorted as the board is: the most recently updated first.
            assert shown(app) == {"todo": ["acme/infra#40", "acme/infra#11"], "progress": [], "blocked": [], "done": ["acme/infra#20"]}
            assert app.current_key() == "card:acme/infra#40" and app.focused is app.query_one("#col-todo")  # the first card
            crumb = app.query_one("#crumb")
            assert str(crumb.render()) == "acme/infra #9 Assigned but untouched"
            await pilot.press("enter")  # one level deeper, and again
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/tools#41"]
            assert str(crumb.render()) == "acme/infra #9 Assigned but untouched › #40 Issue 40"  # the same repository: the number is enough
            await pilot.press("enter")
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/tools#42"]
            assert str(crumb.render()) == "acme/infra #9 Assigned but untouched › #40 Issue 40 › acme/tools #41 Issue 41"
            await pilot.press("escape")  # up a level, onto the issue left
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/tools#41"] and app.current_key() == "card:acme/tools#41" and app.focused is app.query_one("#col-todo")
            await pilot.press("escape", "escape")
            await pilot.pause()
            assert shown(app) == board and app.current_key() == "card:acme/infra#9" and app.focused.highlighted_child.card["key"] == "acme/infra#9"
            assert not crumb.display  # the board itself has no breadcrumb

    asyncio.run(scenario())


def test_the_board_knows_your_login_and_asks_github_for_it_once(monkeypatch):
    assert core.build_board()["viewer"] == "me" and GRAPHQL_CALLS.count("viewer") == 1
    GRAPHQL_CALLS.clear()
    assert core.build_board(force=True)["viewer"] == "me" and "viewer" not in GRAPHQL_CALLS  # it doesn't change: r doesn't ask again
    (core.CONFIG / "viewer-cache.json").unlink()
    monkeypatch.setattr(core, "graphql", lambda *a, **k: pytest.fail("GitHub asked while offline"))
    assert core.cached_board()["viewer"] == ""  # not known yet, and not asked offline


def test_tui_an_opened_issue_shows_every_sub_issue_and_dims_only_someone_elses(sprints, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/infra#9", "acme/infra#14", "acme/infra#31", "acme/infra#40"])
    for key, logins in {"acme/infra#9": ["me"], "acme/infra#14": ["octocat", "me"], "acme/infra#31": ["me"], "acme/infra#40": ["octocat", "hubot"]}.items():
        monkeypatch.setitem(ASSIGNEES, key, logins)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#7")
            await pilot.press("enter")
            await pilot.pause()
            # Covered by #7's sprint (#9 no sprint, #14 planned) or closed long ago (#31): an opened issue shows them all.
            cols = shown(app)
            assert sorted(cols["todo"]) == ["acme/infra#14", "acme/infra#40", "acme/infra#9"] and cols["done"] == ["acme/infra#31"]
            cards = {c.card["key"]: c for c in app.query(tui.CardItem)}
            assert [k for k, c in sorted(cards.items()) if c.has_class("is-theirs")] == ["acme/infra#40"]
            assert not any(c.has_class("is-outside") for c in cards.values())  # outside the sprint is not dimmed in here
            assert "@octocat" in str(cards["acme/infra#40"].query_one(".card-meta").content)
            assert "@" not in "".join(str(lb.content) for lb in cards["acme/infra#14"].query(".card-meta"))  # covered by #7's sprint: no chip either
            await pilot.press("v")
            await pilot.pause()
            row = next(r for r in app.query(tui.CardRow) if r.card["key"] == "acme/infra#40")
            assert row.has_class("is-theirs") and "@octocat" in str(row.query_one(".c-title").content)

    asyncio.run(scenario())


def test_tui_a_refresh_keeps_the_opened_issue_and_falls_back_to_the_nearest_level_left(plan, monkeypatch):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("enter")

            async def refresh():
                await pilot.press("r")
                await app.workers.wait_for_complete()
                await pilot.pause()
                return shown(app), str(app.query_one("#crumb").render())

            assert await refresh() == ({"todo": ["acme/tools#41"], "progress": [], "blocked": [], "done": []}, "acme/infra #9 Assigned but untouched › #40 Issue 40")
            monkeypatch.setitem(SUB_ISSUES, "acme/infra#40", [])  # its only sub-issue moved elsewhere
            app.query_one("#sessions").focus()
            cols, crumb = await refresh()
            assert cols["todo"] == ["acme/infra#40", "acme/infra#11"] and crumb == "acme/infra #9 Assigned but untouched"
            assert app.focused is app.query_one("#sessions")  # a refresh doesn't move the focus out of the sessions panel
            await select_card(app, pilot, "acme/infra#40")
            monkeypatch.setitem(SUB_ISSUES, "acme/infra#9", [])
            cols, _ = await refresh()
            assert "acme/infra#9" in cols["todo"] and cols["unlinked"] == ["cccc3333"] and not app.query_one("#crumb").display

    asyncio.run(scenario())


def test_tui_inside_an_opened_issue_hide_list_view_grouping_and_card_keys_work_on_its_sub_issues(plan, monkeypatch):
    from tavla import tui

    started = []
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": started.append(target) or "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("h")  # hidden at any level
            await pilot.pause()
            assert shown(app)["todo"] == ["acme/infra#11"] and "1 hidden" in str(app.query_one("#status").content)
            assert "acme/infra#40" in core.load_hidden()
            await pilot.press("H")
            await pilot.pause()
            assert next(c for c in app.query(tui.CardItem) if c.card["key"] == "acme/infra#40").has_class("is-hidden")
            await pilot.press("H")

            await select_card(app, pilot, "acme/infra#11")
            await pilot.press("u")  # the status of a sub-issue
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, tui.PickStatus) and app.screen.card["key"] == "acme/infra#11"
            await pilot.press("3")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert STATUS_SETS[-1]["item"] == "PVTI_11" and shown(app)["blocked"] == ["acme/infra#11"]  # still inside acme/infra#9
            await pilot.press("n")  # a session on a sub-issue
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert started == ["https://github.com/acme/infra/issues/11"]

            await pilot.press("v")  # the list shows the current level
            await pilot.pause()
            assert sorted(r.card["key"] for r in app.query(tui.CardRow)) == ["acme/infra#11", "acme/infra#20"] and not app.query(tui.SessRow)
            await pilot.press("g")  # grouped by session state
            await pilot.pause()
            assert [r.group["title"] for r in app.query(tui.GroupRow)] == ["No session"]
            await pilot.press("v", "escape")
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#9" and "acme/infra#9" in shown(app)["backlog"]  # the board, by session state

    asyncio.run(scenario())


def test_tui_enter_on_a_card_only_a_search_shows_focuses_its_sessions_and_opens_nothing(monkeypatch):
    from tavla import tui

    monkeypatch.setitem(SUB_ISSUES, "acme/infra#20", ["acme/infra#90"])  # closed, so its sub-issues are not read

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("slash", *"rotated", "enter")
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#20"
            await pilot.press("enter")
            await pilot.pause()
            assert app.path == [] and any("No sessions on this issue" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def test_tui_the_breadcrumb_cuts_the_titles_to_fit(plan, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(TITLES, "acme/infra#40", "Move every billing endpoint over to the new invoicing API and retire the old one")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(80, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await select_card(app, pilot, "acme/infra#40")
            await pilot.press("enter")
            await pilot.pause()
            text = str(app.query_one("#crumb").render())
            assert len(text) <= 78 and text.startswith("acme/infra #9 Assigned but untouched › #40 Move every") and text.endswith("…")

    asyncio.run(scenario())


def test_tui_enter_on_a_card_without_sub_issues_and_space_on_any_card_focus_its_sessions(plan):
    from tavla import tui

    core.link("cccc3333", "acme/infra#9")
    core.link("cccc3333", "acme/infra#11")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            sessions = app.query_one("#sessions")
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("space")  # an issue with sub-issues: its own sessions
            await pilot.pause()
            assert app.focused is sessions and sessions.highlighted_child.sess["id"] == "cccc3333"
            await pilot.press("escape")  # out of the sessions panel, still on the board
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#9" and app.focused is app.query_one("#col-todo")
            await pilot.press("enter")
            await pilot.pause()
            await select_card(app, pilot, "acme/infra#11")
            await pilot.press("enter")  # no sub-issues: its sessions
            await pilot.pause()
            assert app.focused is sessions and sessions.highlighted_child.sess["id"] == "cccc3333"
            await pilot.press("escape")  # the sessions panel first, then the level
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#11" and "unlinked" not in shown(app)
            await pilot.press("escape")
            await pilot.pause()
            assert "unlinked" in shown(app)
            footer = " ".join(str(k.render()) for k in app.query("FooterKey"))
            assert "Open" in footer and "Sessions" in footer

    asyncio.run(scenario())


def test_metadata_cached_before_sub_issues_were_read_is_fetched_again_at_once(plan):
    core.build_board()
    cache_file = core.CONFIG / "meta-cache.json"
    cache = json.loads(cache_file.read_text())
    for entry in cache.values():  # as the version before this one wrote it
        info = entry["info"] or {}
        info.pop("subIssueKeys", None), info.pop("subIssuesUnread", None), info.pop("closesRead", None)
    cache_file.write_text(json.dumps(cache))
    GRAPHQL_CALLS.clear()
    board = core.build_board()
    assert "refs" in GRAPHQL_CALLS and len(tree(next(c for c in board["cards"] if c["key"] == "acme/infra#9"))) == 3
    GRAPHQL_CALLS.clear()
    core.build_board()
    assert GRAPHQL_CALLS == []  # and then it is cached like the rest


@pytest.fixture
def stack(monkeypatch):
    """One session with stacked PRs: 60 closes acme/infra#61, 62 closes acme/infra#63, 64 closes nothing."""
    job = core.JOBS / "ffff6666"
    job.mkdir()
    prs = [{"kind": "pr", "href": f"https://github.com/acme/infra/pull/{n}"} for n in (60, 62, 64)]
    (job / "state.json").write_text(json.dumps({"name": "stacked work", "state": "working", "intent": "build it", "children": prs, "updatedAt": NOW}))
    monkeypatch.setitem(PULLS, "acme/infra#60", {"state": "OPEN", "closes": ["acme/infra#61"]})
    monkeypatch.setitem(PULLS, "acme/infra#62", {"state": "OPEN", "closes": ["acme/infra#63"]})
    monkeypatch.setitem(PULLS, "acme/infra#64", {"state": "OPEN", "closes": []})


def test_a_card_counts_the_prs_that_close_it_and_its_sessions_prs_that_close_nothing(stack):
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert [p["key"] for p in cards["acme/infra#61"]["prs"]] == ["acme/infra#60", "acme/infra#64"]
    assert [p["key"] for p in cards["acme/infra#63"]["prs"]] == ["acme/infra#62", "acme/infra#64"]
    assert [p["key"] for p in cards["acme/charts#3"]["prs"]] == ["acme/charts#40"]


def test_tui_a_card_counts_only_the_prs_that_close_it_and_the_sessions_prs_that_close_nothing(stack):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            meta = {it.card["key"]: "".join(str(lb.content) for lb in it.query(".card-meta")) for it in app.query(tui.CardItem)}
            assert "⎇ 2 PRs" in meta["acme/infra#61"] and "⎇ 2 PRs" in meta["acme/infra#63"]  # its own and the one closing nothing, not all three

    asyncio.run(scenario())


def test_a_pr_that_closes_more_than_five_issues_links_its_session_to_all_of_them(monkeypatch):
    closes = [f"acme/infra#{n}" for n in range(70, 77)]
    monkeypatch.setitem(PULLS, "acme/charts#40", {"state": "MERGED", "closes": closes})
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    board = core.build_board()
    assert sorted(c["key"] for c in board["cards"] if any(s["id"] == "bbbb2222" for s in c["sessions"])) == closes
    # Only an issue's own lookup reads its sub-issues: a PR's closing list stays slim, so reading 20 costs little.
    pr_fragment = next(q for q in queries if "closingIssuesReferences" in q).split("closingIssuesReferences(first: 20)")[1].split("\n")[0]
    assert "subIssues(" not in pr_fragment and "labels(" not in pr_fragment


# --- sprints ---------------------------------------------------------------------

S14 = {"id": "it14", "title": "Sprint 14", "startDate": "2026-02-23", "duration": 14}
S15 = {"id": "it15", "title": "Sprint 15", "startDate": "2026-03-09", "duration": 14}
S16 = {"id": "it16", "title": "Sprint 16", "startDate": "2026-03-23", "duration": 14}
SPRINT_FIELD = {"id": "PVTIF_sprint", "configuration": {"iterations": [S15, S16], "completedIterations": [S14]}}
# The team project is a backlog project too, so every open item of it has a card unless the sprint filter takes it off.
SPRINT_ITEMS = [
    item("acme/infra", 7, "Deploy is flaky", "Blocked", S15),  # in the current sprint, with a session that needs me
    item("acme/infra", 9, "Assigned but untouched", "Todo"),  # no sprint: off the board; the parent of acme/infra#11
    item("acme/infra", 13, "Slipped work", "In progress", S14),  # a leftover
    item("acme/infra", 14, "Next up", "Todo", S16),  # planned
    item("acme/charts", 3, "Upgrade chart", "In progress"),  # no sprint, but a working session keeps it
    item("acme/infra", 31, "Closed since", "Todo"),  # closed after the list was cached: exempt
]


@pytest.fixture
def sprints(monkeypatch):
    """The team project names its iteration field; today is the second day of Sprint 15."""
    monkeypatch.setattr(
        core,
        "PROJECTS",
        [{"owner": "me", "number": "1", "is_backlog": True}, {"owner": "team", "number": "23", "is_backlog": True, "sprint": "Sprint"}, {"owner": "extra", "number": "2", "is_backlog": False}],
    )
    monkeypatch.setitem(PROJECTS, "team", SPRINT_ITEMS)
    monkeypatch.setitem(CLOSED_PROJECTS, "team", [])
    SPRINT_FIELDS["team"] = SPRINT_FIELD
    monkeypatch.setattr(core, "today", lambda: date(2026, 3, 10))


def sprint_of(board):
    return {k: (c["sprint"], c["searchOnly"]) for k, c in every_card(board).items()}


def test_only_issues_in_the_sprint_stay_on_the_board(sprints):
    board = core.build_board()
    cards = sprint_of(board)
    assert cards["acme/infra#7"] == ({"title": "Sprint 15", "state": "current"}, False)
    assert cards["acme/infra#13"] == ({"title": "Sprint 14", "state": "leftover"}, False)
    assert cards["acme/infra#14"] == ({"title": "Sprint 16", "state": "planned"}, True)
    assert cards["acme/infra#9"] == ({"title": "", "state": "none"}, True)
    assert cards["acme/charts#3"] == ({"title": "", "state": "none"}, False)  # a session keeps it
    assert cards["acme/infra#11"] == (None, False)  # on no sprint project
    assert cards["acme/infra#31"][0] is None  # closed: exempt
    assert board["sprints"] == [{"project": "team/23", "title": "Sprint 15", "daysLeft": 13}]
    text = core.summary(board, "status")
    assert "Next up" not in text and "Assigned but untouched" not in text and "Slipped work" in text


def test_between_two_sprints_the_last_started_one_is_current(sprints, monkeypatch):
    monkeypatch.setattr(core, "today", lambda: date(2026, 3, 22))  # the last day of Sprint 15
    assert core.build_board()["sprints"] == [{"project": "team/23", "title": "Sprint 15", "daysLeft": 1}]
    short = {**S15, "duration": 7}  # ended on the 15th; Sprint 16 starts on the 23rd
    SPRINT_FIELDS["team"] = {"id": "PVTIF_sprint", "configuration": {"iterations": [S16], "completedIterations": [short, S14]}}
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 7, "Deploy is flaky", "Blocked", short), *SPRINT_ITEMS[1:]])
    board = core.build_board(force=True)
    assert board["sprints"] == [{"project": "team/23", "title": "Sprint 15", "daysLeft": -6}]
    assert sprint_of(board)["acme/infra#7"] == ({"title": "Sprint 15", "state": "current"}, False)  # not a leftover in the gap
    monkeypatch.setattr(core, "today", lambda: date(2026, 2, 1))  # before any sprint started
    board = core.build_board()
    assert board["sprints"] == [] and sprint_of(board)["acme/infra#13"] == ({"title": "Sprint 14", "state": "planned"}, True)


def test_an_issue_in_the_sprint_on_one_sprint_project_is_in_the_sprint(sprints, lone_todo, monkeypatch):
    monkeypatch.setitem(core.PROJECTS[0], "sprint", "Sprint")  # the backlog project is a sprint project too
    SPRINT_FIELDS["me"] = SPRINT_FIELD
    monkeypatch.setitem(PROJECTS, "me", [item("acme/infra", 9, "Assigned but untouched", "Todo", S15), item("acme/infra", 11, "Personal todo", "Todo", S16)])
    cards = sprint_of(core.build_board())
    assert cards["acme/infra#9"] == ({"title": "Sprint 15", "state": "current"}, False)  # no sprint on the team project
    assert cards["acme/infra#11"] == ({"title": "Sprint 16", "state": "planned"}, True)


def test_a_session_keeps_a_card_outside_the_sprint_on_the_board(sprints):
    core.link("cccc3333", "acme/infra#9")
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert (cards["acme/infra#9"]["searchOnly"], cards["acme/infra#9"]["sprint"]["state"]) == (False, "none")
    assert cards["acme/infra#9"]["sprintItem"] == {"project": "team/23", "itemId": "PVTI_9"}


def test_a_misnamed_sprint_field_is_reported_and_its_project_shows_as_before(sprints, monkeypatch):
    SPRINT_FIELDS["team"] = None  # GitHub answers null for a field it doesn't have
    monkeypatch.setitem(core.PROJECTS[1], "sprint", "Sprnt")
    board = core.build_board()
    assert 'project team/23: no iteration field "Sprnt"' in board["errors"]
    assert board["sprints"] == [] and not any(c["sprint"] or c["sprintFiltered"] for c in board["cards"])
    assert not any(c["searchOnly"] for c in board["cards"] if c["isOpen"])
    GRAPHQL_CALLS.clear()
    again = core.build_board()  # from the cache, which remembers the field is missing
    assert GRAPHQL_CALLS == [] and 'project team/23: no iteration field "Sprnt"' in again["errors"]


def test_sprint_data_is_cached_and_used_offline_whatever_its_age(sprints, monkeypatch):
    core.build_board()
    cache = json.loads((core.CONFIG / "projects-cache.json").read_text())
    (core.CONFIG / "projects-cache.json").write_text(json.dumps({**cache, "at": 0}))
    GRAPHQL_CALLS.clear()
    board = core.cached_board()
    assert GRAPHQL_CALLS == [] and board["sprints"][0]["title"] == "Sprint 15"
    assert sprint_of(board)["acme/infra#9"] == ({"title": "", "state": "none"}, True)

    monkeypatch.setattr(core, "graphql", lambda query, variables=None: {})  # GitHub can't be read
    board = core.build_board(force=True)
    assert sprint_of(board)["acme/infra#14"] == ({"title": "Sprint 16", "state": "planned"}, True)  # the cached field stands


def test_unreadable_sprint_data_with_nothing_cached_fails_open(sprints, monkeypatch):
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: {} if "projectV2" in query and variables["owner"] == "team" else fake_graphql(query, variables))
    board = core.build_board()
    assert any("team/23: not readable" in e for e in board["errors"]) and board["sprints"] == []
    assert not any(c["sprintFiltered"] for c in board["cards"])


def test_a_cache_from_before_the_sprint_key_is_fetched_again_at_once(sprints, monkeypatch):
    sprint_project = core.PROJECTS[1]
    monkeypatch.setattr(core, "PROJECTS", [{k: v for k, v in p.items() if k != "sprint"} for p in core.PROJECTS])
    core.build_board()  # caches the lists without sprints
    monkeypatch.setattr(core, "PROJECTS", [core.PROJECTS[0], sprint_project, core.PROJECTS[2]])
    GRAPHQL_CALLS.clear()
    board = core.build_board()
    assert "project team" in GRAPHQL_CALLS and board["sprints"][0]["title"] == "Sprint 15"


def test_config_names_a_projects_sprint_field():
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text('[[projects]]\nowner = "octo-org"\nnumber = 9\nsprint = "Iteration"\n\n[[projects]]\nowner = "octo"\nnumber = 4\n')
    core.load_config()
    assert core.PROJECTS == [{"owner": "octo-org", "number": "9", "is_backlog": False, "sprint": "Iteration"}, {"owner": "octo", "number": "4", "is_backlog": False}]


def test_dump_leaves_issues_outside_the_sprint_out_and_json_marks_them_search_only(sprints, capsys):
    assert core.main(["json"]) == 0
    cards = {c["key"]: c for c in json.loads(capsys.readouterr().out)["cards"]}
    assert cards["acme/infra#14"]["searchOnly"] and cards["acme/infra#14"]["sprint"] == {"title": "Sprint 16", "state": "planned"}
    assert all("sprint" in c for c in cards.values()) and cards["acme/infra#11"]["sprint"] is None
    assert core.main(["dump"]) == 0
    out = capsys.readouterr().out
    assert "Next up" not in out and "Assigned but untouched" not in out and "Deploy is flaky" in out


def test_a_new_issue_added_to_the_sprint_lands_in_the_first_sprint_projects_current_sprint(sprints):
    core.build_board()
    issue = core.create_issue("me/todo", "Write it down")
    assert core.add_to_sprint(issue) == {"project": "team/23", "itemId": "PVTI_new", "sprint": "Sprint 15"}
    assert SPRINT_WRITES == [("add", {"project": "PVT_team", "content": "I_77"}), ("iteration", {"project": "PVT_team", "item": "PVTI_new", "field": "PVTIF_sprint", "iteration": "it15"})]
    GRAPHQL_CALLS.clear()
    card = next(c for c in core.build_board()["cards"] if c["key"] == "me/todo#77")
    assert card["sprint"] == {"title": "Sprint 15", "state": "current"} and not card["searchOnly"]
    assert not any(c.startswith("project") for c in GRAPHQL_CALLS)  # from the patched cache


def test_joining_the_sprint_moves_an_issue_outside_it_planned_or_not_into_the_current_sprint(sprints):
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert core.join_current_sprint(cards["acme/infra#13"]) is False and SPRINT_WRITES == []  # a leftover is in the sprint
    assert core.join_current_sprint(cards["acme/infra#14"]) is True  # planned for Sprint 16
    assert core.join_current_sprint(cards["acme/infra#9"]) is True  # no sprint
    assert SPRINT_WRITES == [("iteration", {"project": "PVT_team", "item": f"PVTI_{n}", "field": "PVTIF_sprint", "iteration": "it15"}) for n in (14, 9)]
    cards = sprint_of(core.build_board())
    assert cards["acme/infra#14"] == ({"title": "Sprint 15", "state": "current"}, False) and cards["acme/infra#9"][1] is False


def test_tui_cards_outside_the_current_sprint_carry_a_sprint_chip_warning_where_something_is_off(sprints, lone_todo):
    from tavla import tui

    core.link("cccc3333", "acme/infra#14")  # planned, kept by a session
    core.link("cccc3333", "acme/infra#9")  # no sprint and not started, kept by a session

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            meta = {it.card["key"]: "".join(str(lb.content) for lb in it.query(".card-meta")) for it in app.query(tui.CardItem)}
            assert "[$warning]Sprint 14[/]" in meta["acme/infra#13"]  # a leftover
            assert "[$warning]no sprint[/]" in meta["acme/charts#3"]  # started work with no sprint
            assert "[$text-muted]no sprint[/]" in meta["acme/infra#9"]  # plain backlog
            assert "[$text-muted]Sprint 16[/]" in meta["acme/infra#14"]  # planning
            assert "Sprint" not in meta["acme/infra#7"] and "sprint" not in meta["acme/infra#11"]  # current sprint, no sprint project

            await pilot.press("v")
            await pilot.pause()
            assert [str(lb.render()) for lb in app.query_one(".list-head").query(tui.Label)][3:5] == ["Status", "Sprint"]
            rows = {r.card["key"]: str(r.query_one(".c-sprint").content) for r in app.query(tui.CardRow)}
            assert rows["acme/infra#13"] == "[$warning]Sprint 14[/]" and rows["acme/infra#7"] == ""

    asyncio.run(scenario())


def test_tui_s_shows_the_issues_outside_the_sprint_dimmed_and_the_status_line_counts_them(sprints):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            def keys():
                return {it.card["key"]: it.has_class("is-outside") for it in app.query(tui.CardItem)}

            assert "acme/infra#14" not in keys() and "acme/infra#9" not in keys()
            status = str(app.query_one("#status").content)
            assert "Sprint 15 · 13 days left · 2 outside" in status
            await pilot.press("s")
            await pilot.pause()
            assert keys()["acme/infra#14"] and keys()["acme/infra#9"] and not keys()["acme/infra#13"]
            assert "2 outside (shown, s toggles)" in str(app.query_one("#status").content)
            await pilot.press("v")
            await pilot.pause()
            assert next(r for r in app.query(tui.CardRow) if r.card["key"] == "acme/infra#14").has_class("is-outside")
            assert len(app.query_one(tui.SessRow).query(tui.Label)) == len(app.query_one(".list-head").query(tui.Label))  # unlinked rows keep the cells lined up
            await pilot.press("s")
            await pilot.pause()
            assert "acme/infra#14" not in [r.card["key"] for r in app.query(tui.CardRow)]

            # A toggle keeps a selection that is still on the board, even with the focus in another column.
            await pilot.press("v")
            await pilot.pause()
            blocked = app.query_one("#col-blocked")
            blocked.focus()
            blocked.index = 0
            await pilot.pause()
            app.query_one("#col-progress").focus()
            await pilot.press("s")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#7"
            await pilot.press("s")
            await pilot.pause()

            await pilot.press("slash", *"next up")  # a search finds them with s off
            await pilot.pause()
            assert list(keys()) == ["acme/infra#14"]
            assert "1 of 9 issues" in str(app.query_one("#status").content)  # what a search reaches is what it counts against

    asyncio.run(scenario())


def test_tui_new_issue_is_added_to_the_current_sprint_unless_unticked(sprints, monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "attach", lambda sid, title="", dry_run=False, cwd="": "")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("i")
            await pilot.pause()
            box = app.screen.query_one("#issue-sprint", tui.Checkbox)
            assert box.value is True and str(box.label) == "Add to Sprint 15"
            await pilot.press(*"Planned work", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [kind for kind, _ in SPRINT_WRITES] == ["add", "iteration"] and SPRINT_WRITES[1][1]["iteration"] == "it15"
            await pilot.press("escape")  # no session
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "card:me/todo#77" in [app.item_key(it) for it in app.query(tui.CardItem)]  # in the sprint: on the board

            SPRINT_WRITES.clear()
            await pilot.press("i")
            await pilot.pause()
            app.screen.query_one("#issue-sprint", tui.Checkbox).value = False
            await pilot.press(*"Backlog idea", "enter")
            await app.workers.wait_for_complete()
            assert SPRINT_WRITES == []

    asyncio.run(scenario())


def test_tui_i_inside_an_opened_issue_creates_a_sub_issue_on_its_project_that_shows_in_it_covered(sprints, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/infra#9"])
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#7")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            dialog = app.screen
            assert isinstance(dialog, tui.NewIssue) and not dialog.query("#issue-sprint")  # a sub-issue is covered: no sprint box
            assert "New sub-issue of acme/infra#7 Deploy is flaky" in str(dialog.query_one(tui.Label).content)
            repos = dialog.query_one("#issue-repo", tui.RadioSet)
            assert repos.pressed_index == 0 and "acme/infra" in str(repos.pressed_button.label)  # its parent's repository, though not an issue_repo
            await pilot.press(*"Write the runbook", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert ["gh", "issue", "create", "--repo", "acme/infra", "--title", "Write the runbook", "--body", "", "--assignee", "@me"] in calls
            assert GH_API_CALLS == [["gh", "api", "repos/acme/infra/issues/77"], ["gh", "api", "repos/acme/infra/issues/7/sub_issues", "-X", "POST", "-F", "sub_issue_id=9077"]]
            assert SPRINT_WRITES == [("add", {"project": "PVT_team", "content": "I_kw77"})]  # on its parent's project, in no sprint
            assert isinstance(app.screen, tui.AskPrompt)  # the optional session, as for any new issue
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert sorted(shown(app)["todo"]) == ["acme/infra#77", "acme/infra#9"]  # the next refresh, without waiting for GitHub's search
            new = next(it for it in app.query(tui.CardItem) if it.card["key"] == "acme/infra#77")
            assert new.card["sprint"]["state"] == "covered" and "sprint" not in "".join(str(lb.content) for lb in new.query(".card-meta")).lower()

    asyncio.run(scenario())


def test_tui_a_sub_issue_that_could_not_be_linked_stays_created_and_the_message_names_it(plan, monkeypatch):
    from tavla import tui

    def no_link(argv, timeout=60, cwd=None):
        if argv[2].endswith("/sub_issues"):
            raise RuntimeError("gh api repos/acme/infra/issues/9/sub_issues: HTTP 422")
        return fake_run(argv, timeout, cwd)

    monkeypatch.setattr(core, "run", no_link)

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            await pilot.press(*"Loose end", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            errors = [str(n.message) for n in app._notifications if n.severity == "error"]
            assert any("https://github.com/acme/infra/issues/77" in e and "sub-issue of acme/infra#9" in e and "HTTP 422" in e for e in errors)
            assert isinstance(app.screen, tui.AskPrompt)  # created all the same: a session can still start on it

    asyncio.run(scenario())


def test_tui_starting_work_on_an_issue_outside_the_sprint_moves_it_into_the_sprint(sprints, monkeypatch):
    from tavla import tui

    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("s")  # shows acme/infra#9, Todo with no sprint
            await pilot.pause()
            todo = app.query_one("#col-todo")
            todo.focus()
            todo.index = next(i for i, it in enumerate(todo.children) if app.item_key(it) == "card:acme/infra#9")
            await pilot.pause()
            await pilot.press("n")
            await pilot.pause()
            box = app.screen.query_one("#to-progress", tui.Checkbox)
            assert box.value is True and str(box.label) == "Move the issue from Todo to In Progress and into Sprint 15"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert [v["item"] for v in STATUS_SETS] == ["PVTI_9"]
            assert SPRINT_WRITES == [("iteration", {"project": "PVT_team", "item": "PVTI_9", "field": "PVTIF_sprint", "iteration": "it15"})]

    asyncio.run(scenario())


def test_tui_a_covered_sub_issue_has_no_sprint_chip_and_n_offers_only_in_progress(sprints, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/infra#9"])  # Todo with no sprint, under a board issue in Sprint 15
    monkeypatch.setattr(core, "new_session", lambda target, prompt="", title="": "dddd4444")

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            assert "Sprint 15 · 13 days left · 1 outside" in str(app.query_one("#status").content)  # only acme/infra#14, planned
            await select_card(app, pilot, "acme/infra#7")
            await pilot.press("enter")
            await pilot.pause()
            assert app.current_key() == "card:acme/infra#9"
            meta = "".join(str(lb.content) for lb in app.query_one(tui.CardItem).query(".card-meta"))
            assert "sprint" not in meta.lower()
            await pilot.press("n")
            await pilot.pause()
            box = app.screen.query_one("#to-progress", tui.Checkbox)
            assert box.value is True and str(box.label) == "Move the issue from Todo to In Progress"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert [v["item"] for v in STATUS_SETS] == ["PVTI_9"] and SPRINT_WRITES == []

    asyncio.run(scenario())


def test_sub_issues_outside_the_sprint_are_in_the_tree_and_a_search_only_cards_subtree_is_not_read(sprints, monkeypatch):
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/infra#9"])  # no sprint, under a board issue in the sprint
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#14", ["acme/infra#80"])  # planned: search-only
    queries = []
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: queries.append(query) or fake_graphql(query, variables))
    cards = every_card(core.build_board())
    assert tree(cards["acme/infra#7"]) == [("acme/infra#9", "Todo", [("acme/infra#11", "Todo", [])])]
    assert cards["acme/infra#9"]["sprint"]["state"] == "covered" and not cards["acme/infra#9"]["isBoardIssue"]
    assert not cards["acme/infra#11"]["isBoardIssue"]  # under a board issue, two levels down
    assert cards["acme/infra#14"]["subtree"] == [] and not cards["acme/infra#14"]["isBoardIssue"]
    assert not any("issueOrPullRequest(number: 80)" in q for q in queries)


def test_a_sub_issue_under_a_board_issue_in_the_sprint_is_covered_not_outside(sprints, monkeypatch):
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#7", ["acme/infra#9", "acme/infra#14"])  # no sprint, and planned, under the current sprint
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#13", ["acme/charts#3"])  # no sprint, under a leftover
    board = core.build_board()
    cards = sprint_of(board)
    assert cards["acme/infra#9"] == ({"title": "", "state": "covered"}, False)
    assert cards["acme/infra#14"] == ({"title": "Sprint 16", "state": "covered"}, False)
    assert cards["acme/infra#11"] == (None, False)  # two levels down, on no sprint project: no sprint to cover
    assert cards["acme/charts#3"] == ({"title": "", "state": "covered"}, False)
    assert not any(c["sprintFiltered"] for c in every_card(board).values())


def test_a_sub_issue_under_a_board_issue_on_no_sprint_project_keeps_its_own_sprint(sprints, monkeypatch, capsys):
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#11", ["acme/infra#14"])  # planned, under a board issue on no sprint project
    monkeypatch.delitem(PARENTS, "acme/infra#11")
    monkeypatch.setitem(SUB_ISSUES, "acme/infra#9", [])
    assert core.main(["json"]) == 0
    cards = {c["key"]: c for c in json.loads(capsys.readouterr().out)["cards"]}
    assert cards["acme/infra#11"]["sprint"] is None and cards["acme/infra#11"]["isBoardIssue"]
    sub = cards["acme/infra#11"]["subtree"][0]
    assert (sub["key"], sub["sprint"], sub["sprintFiltered"]) == ("acme/infra#14", {"title": "Sprint 16", "state": "planned"}, True)


def test_a_sub_issue_under_a_board_issue_outside_the_sprint_keeps_its_own_sprint(sprints, monkeypatch):
    monkeypatch.setitem(SUB_ISSUES, "acme/charts#3", ["acme/infra#14"])  # planned, under a board issue with no sprint that a session keeps
    board = core.build_board()
    cards = sprint_of(board)
    assert cards["acme/charts#3"] == ({"title": "", "state": "none"}, False)
    assert cards["acme/infra#14"] == ({"title": "Sprint 16", "state": "planned"}, True)
    assert [s["key"] for s in every_card(board)["acme/charts#3"]["subtree"]] == ["acme/infra#14"]


def test_an_issue_with_a_session_whose_parent_is_outside_the_sprint_is_a_board_issue(sprints):
    core.link("cccc3333", "acme/infra#11")  # its parent acme/infra#9 is mine but outside the sprint
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert cards["acme/infra#11"]["isBoardIssue"] and not cards["acme/infra#9"]["isBoardIssue"]
    assert cards["acme/infra#7"]["isBoardIssue"] and cards["acme/charts#3"]["isBoardIssue"]  # a session, and no candidate above


def test_tui_without_a_sprint_project_has_no_sprint_cell_and_s_says_which_key_to_add():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("s", "v")
            await pilot.pause()
            assert any('sprint = "' in str(n.message) for n in app._notifications)
            assert "Sprint" not in [str(lb.render()) for lb in app.query_one(".list-head").query(tui.Label)]
            assert not app.query(".c-sprint") and "outside" not in str(app.query_one("#status").content)

    asyncio.run(scenario())


# --- priority --------------------------------------------------------------------

ORDER = ["Critical", "High", "Medium", "Low"]


@pytest.fixture
def priorities(monkeypatch):
    """Both the backlog project and the team project name their Priority field, the team's options in lower case.

    acme/infra#7 has no priority on the backlog project and Critical on the team's; acme/infra#11 has High on the
    backlog project and Low on the team's. The team's recently closed issues carry their priority too."""
    monkeypatch.setitem(core.PROJECTS[0], "priority", "Priority")
    monkeypatch.setitem(core.PROJECTS[1], "priority", "Priority")
    PRIORITY_FIELDS["me"] = {"name": "Priority", "options": ORDER}
    PRIORITY_FIELDS["team"] = {"name": "Priority", "options": [o.lower() for o in ORDER]}
    monkeypatch.setitem(
        PROJECTS, "me", [item("acme/infra", 7, "Deploy is flaky", ""), item("acme/infra", 11, "Personal todo", "Todo", priority="High"), item("acme/infra", 12, "Finished thing", "Done")]
    )
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 7, "Deploy is flaky", "Blocked", priority="critical"), item("acme/infra", 11, "Personal todo", "Todo", priority="low")])
    # acme/infra#20 is one of mine closed two days ago; acme/infra#33 is someone else's, on a project that is no backlog.
    monkeypatch.setitem(CLOSED_PROJECTS, "team", [closed_item("acme/infra", 20, "Rotated the key", 2, "medium"), closed_item("acme/infra", 33, "Not mine", 3, "high")])


def priority_of(board):
    return {k: c["priority"] for k, c in every_card(board).items()}


def test_an_issue_takes_its_priority_from_the_first_project_holding_one_matched_by_name(priorities):
    board = core.build_board()
    cards = priority_of(board)
    assert cards["acme/infra#11"] == "High"  # the backlog project comes first
    assert cards["acme/infra#7"] == "Critical"  # none on the backlog project: the team's, by its name in the first project's spelling
    assert cards["acme/infra#9"] is None and cards["acme/charts#3"] is None  # on no project
    assert board["priorities"] == ORDER  # the lane order: the options of the first project with the key


def test_a_closed_issue_takes_its_priority_from_the_closed_lookup_and_only_backlog_projects_add_cards(priorities):
    board = core.build_board()
    cards = priority_of(board)
    assert cards["acme/infra#20"] == "Medium"  # closed, so on no project list: from the recently closed items
    assert "acme/infra#33" not in cards  # a closed item of a project that is no backlog lends its priority only
    assert sorted(c for c in GRAPHQL_CALLS if c.startswith("closed project")) == ["closed project me", "closed project team"]


def test_a_misnamed_priority_field_is_reported_and_its_project_gives_no_priority(priorities, monkeypatch):
    monkeypatch.setitem(core.PROJECTS[1], "priority", "Prio")
    board = core.build_board()
    assert 'project team/23: no single-select field "Prio"' in board["errors"]
    cards = priority_of(board)
    assert cards["acme/infra#7"] is None and cards["acme/infra#11"] == "High" and cards["acme/infra#20"] is None


def test_a_sub_issue_has_its_own_priority_never_its_parents(priorities, plan, monkeypatch):
    monkeypatch.setitem(PROJECTS, "team", [*PROJECTS["team"], item("acme/infra", 9, "Assigned but untouched", "Todo", priority="critical")])
    board = core.build_board()
    parent = tree_card(board, "acme/infra#9")
    assert parent["priority"] == "Critical"
    assert {c["key"]: c["priority"] for c in parent["subtree"]} == {"acme/infra#11": "High", "acme/infra#40": None, "acme/infra#20": "Medium"}


def test_json_carries_each_cards_priority_and_dump_prints_it_next_to_the_status(priorities, capsys):
    assert core.main(["json"]) == 0
    board = json.loads(capsys.readouterr().out)
    assert all("priority" in c for c in board["cards"]) and board["priorities"] == ORDER
    assert {c["key"]: c["priority"] for c in board["cards"]}["acme/infra#7"] == "Critical"
    assert core.main(["dump"]) == 0
    out = capsys.readouterr().out
    assert "- acme/infra#7 Deploy is flaky [Critical · ! 1s/1 live]" in out
    assert "  - acme/infra#11 Personal todo [Todo · High]" in out
    assert core.main(["dump", "--group", "session"]) == 0
    assert "- acme/infra#7 Deploy is flaky [Blocked · Critical]" in capsys.readouterr().out


def test_a_search_matches_the_priority_name(priorities):
    cards = {c["key"]: c for c in core.build_board()["cards"]}
    assert core.matches(cards["acme/infra#7"], "critical") and not core.matches(cards["acme/charts#3"], "critical")


def test_a_cache_from_before_the_priority_key_is_fetched_again_at_once(priorities, monkeypatch):
    keyed = [dict(p) for p in core.PROJECTS]
    monkeypatch.setattr(core, "PROJECTS", [{k: v for k, v in p.items() if k != "priority"} for p in keyed])
    assert priority_of(core.build_board())["acme/infra#7"] is None  # caches the lists without priorities
    monkeypatch.setattr(core, "PROJECTS", keyed)
    GRAPHQL_CALLS.clear()
    board = core.build_board()
    assert {"project team", "closed project team"} <= set(GRAPHQL_CALLS)
    assert priority_of(board)["acme/infra#7"] == "Critical" and priority_of(board)["acme/infra#20"] == "Medium"


def test_priorities_are_cached_and_used_offline(priorities, monkeypatch):
    core.build_board()
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: {})  # GitHub can't be read
    board = core.build_board(force=True)
    assert priority_of(board)["acme/infra#7"] == "Critical" and board["priorities"] == ORDER


def test_a_warm_refresh_with_priorities_only_lists_the_sessions(priorities, monkeypatch):
    core.build_board()
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(" ".join(argv)) or fake_run(argv, timeout, cwd))
    monkeypatch.setattr(core, "graphql", lambda query, variables=None: calls.append(query) or fake_graphql(query, variables))
    board = core.build_board()
    assert calls == ["claude agents --json"]
    assert priority_of(board)["acme/infra#7"] == "Critical"


def test_set_priority_writes_the_option_of_that_name_on_the_project_the_priority_comes_from_and_reads_the_options_once(priorities, monkeypatch):
    monkeypatch.setitem(PROJECTS, "me", [*PROJECTS["me"], item("acme/infra", 13, "Fresh", "Todo")])
    cards = every_card(core.build_board())
    assert cards["acme/infra#7"]["priorityItem"] == {"project": "team/23", "itemId": "PVTI_7"}  # none on the backlog project: the team's gives it
    assert cards["acme/infra#13"]["priorityItem"] == {"project": "me/1", "itemId": "PVTI_13"}  # no priority anywhere: the first priority project holding it
    assert cards["acme/infra#9"]["priorityItem"] is None  # on no project
    GRAPHQL_CALLS.clear()
    assert core.set_priority(cards["acme/infra#7"], "HIGH") == "high"  # matched by name, ignoring case; the team's own spelling comes back
    assert core.set_priority(cards["acme/infra#7"], "Low") == "low"
    assert PRIORITY_SETS == [{"project": "PVT_team", "item": "PVTI_7", "field": "PVTSSF_priority_team", "option": o} for o in ("team-high", "team-low")]
    assert GRAPHQL_CALLS == ["priority field team"] and STATUS_SETS == []
    board = core.build_board()
    assert priority_of(board)["acme/infra#7"] == "Low"  # from the patched cache, by its name in the lane order
    assert not any(c.startswith("project") for c in GRAPHQL_CALLS)
    with pytest.raises(RuntimeError, match="project team/23 has no Priority option Someday"):
        core.set_priority(cards["acme/infra#7"], "Someday")
    assert len(PRIORITY_SETS) == 2


def test_set_priority_to_none_clears_it_on_that_project(priorities, monkeypatch):
    monkeypatch.setitem(PROJECTS, "team", [item("acme/infra", 7, "Deploy is flaky", "Blocked", priority="critical")])
    card = every_card(core.build_board())["acme/infra#11"]
    assert core.set_priority(card, None) is None
    assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_priority_me", "option": None}]
    assert priority_of(core.build_board())["acme/infra#11"] is None


def test_set_priority_on_an_issue_on_no_priority_project_adds_it_to_the_first_one(priorities):
    card = every_card(core.build_board())["acme/infra#9"]
    assert core.set_priority(card, "Medium") == "Medium"
    assert SPRINT_WRITES == [("add", {"project": "PVT_me", "content": "I_9"})]
    assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-medium"}]
    card = every_card(core.build_board())["acme/infra#9"]
    assert card["priority"] == "Medium" and card["priorityItem"] == {"project": "me/1", "itemId": "PVTI_new"}


def test_set_priority_puts_a_board_issue_it_adds_to_a_sprint_project_in_the_current_sprint_so_it_stays_on_the_board(priorities, plan, monkeypatch):
    monkeypatch.setitem(core.PROJECTS[0], "sprint", "Sprint")
    SPRINT_FIELDS["me"] = SPRINT_FIELD
    monkeypatch.setattr(core, "today", lambda: date(2026, 3, 10))
    board = core.build_board()
    assert not every_card(board)["acme/infra#9"]["searchOnly"]  # on no project
    core.set_priority(every_card(board)["acme/infra#9"], "High")
    assert SPRINT_WRITES == [("add", {"project": "PVT_me", "content": "I_9"}), ("iteration", {"project": "PVT_me", "item": "PVTI_new", "field": "PVTIF_sprint", "iteration": "it15"})]
    card = every_card(core.build_board())["acme/infra#9"]
    assert card["sprint"] == {"title": "Sprint 15", "state": "current"} and not card["searchOnly"] and card["priority"] == "High"
    # A sub-issue stays inside its board issue whatever its sprint: it is only added.
    SPRINT_WRITES.clear()
    core.set_priority(tree_card(core.build_board(), "acme/infra#9", "acme/infra#40"), "Low")
    assert [kind for kind, _ in SPRINT_WRITES] == ["add"]


def test_set_priority_on_an_issue_it_adds_is_set_even_when_no_sprint_has_started(priorities, monkeypatch):
    monkeypatch.setitem(core.PROJECTS[0], "sprint", "Sprint")
    SPRINT_FIELDS["me"] = SPRINT_FIELD
    monkeypatch.setattr(core, "today", lambda: date(2026, 1, 1))  # before every sprint
    card = every_card(core.build_board())["acme/infra#9"]
    with pytest.raises(RuntimeError, match="priority set, but not put in the current sprint of project me/1: .*no sprint has started"):
        core.set_priority(card, "High")
    assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]
    card = every_card(core.build_board())["acme/infra#9"]
    assert card["priority"] == "High" and card["priorityItem"] == {"project": "me/1", "itemId": "PVTI_new"}


def test_set_priority_refuses_a_closed_issue(priorities):
    card = every_card(core.build_board())["acme/infra#20"]
    assert card["priority"] == "Medium" and card["priorityItem"] is None
    with pytest.raises(RuntimeError, match="acme/infra#20 is closed"):
        core.set_priority(card, "High")
    assert PRIORITY_SETS == [] and SPRINT_WRITES == []


def test_config_names_a_projects_priority_field():
    core.CONFIG.mkdir(parents=True)
    (core.CONFIG / "config.toml").write_text('[[projects]]\nowner = "octo-org"\nnumber = 9\npriority = "Priority"\n\n[[projects]]\nowner = "octo"\nnumber = 4\n')
    core.load_config()
    assert core.PROJECTS == [{"owner": "octo-org", "number": "9", "is_backlog": False, "priority": "Priority"}, {"owner": "octo", "number": "4", "is_backlog": False}]


@pytest.fixture
def lanes(priorities, lone_todo, monkeypatch):
    """Todo holds a Critical, a Low and two cards with no priority; In Progress a High; Blocked a Critical. No card is Medium."""
    monkeypatch.setitem(
        PROJECTS,
        "me",
        [
            item("acme/infra", 7, "Deploy is flaky", ""),
            item("acme/infra", 11, "Personal todo", "Todo", priority="Low"),
            item("acme/infra", 13, "Urgent chore", "Todo", priority="Critical"),
            item("acme/infra", 14, "Under way", "In progress", priority="High"),
        ],
    )


def lane_board(app):
    """The lanes drawn, top to bottom: each lane's title and its cards by column."""
    from tavla import tui

    out = []
    for lane in app.query(".lane"):
        if lane.display:
            cells = {cell.col: [it.card["key"] for it in cell.children if not it.disabled] for cell in lane.query(tui.LaneCell)}
            out.append((str(lane.border_title), {col: keys for col, keys in cells.items() if keys}))
    return out


def test_tui_the_board_is_in_priority_lanes_in_option_order_with_no_priority_last_and_empty_lanes_hidden(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert lane_board(app) == [
                ("Critical · 2", {"todo": ["acme/infra#13"], "blocked": ["acme/infra#7"]}),
                ("High · 1", {"progress": ["acme/infra#14"]}),
                ("Low · 1", {"todo": ["acme/infra#11"]}),
                ("No priority · 2", {"todo": ["acme/charts#3", "acme/infra#9"]}),
            ]  # no Medium lane: no card is Medium
            assert str(app.query_one("#count-todo").render()) == "4"  # a column's header counts it across the lanes
            # Every lane keeps every column, lined up under the headers.
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            drawn = [cell for cell in app.query(tui.LaneCell) if cell.region.height]
            assert {cell.col for cell in drawn} == {"todo", "progress", "blocked"} and len({cell.lane for cell in drawn}) == 4
            for cell in drawn:
                head = app.query_one(f"#header-{cell.col}").region
                assert (cell.region.x, cell.region.width) == (head.x, head.width)
            # Unlinked stays a full-height column beside the lanes, outside them.
            unlinked = app.query_one("#col-unlinked")
            assert all(a.id != "lanes" for a in unlinked.ancestors)
            assert unlinked.region.right > app.query_one("#header-done").region.right
            assert unlinked.parent.region.height == app.query_one(".lane-grid").region.height
            assert "⚑" not in card_text(app, "acme/infra#7")  # the lane says the priority: no chip

    asyncio.run(scenario())


def test_tui_shift_p_switches_the_lanes_off_with_a_priority_chip_on_the_cards_and_back_on(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#7")
            await pilot.press("P")
            await pilot.pause()
            assert not app.query(".lane") and set(shown(app)["todo"]) == {"acme/charts#3", "acme/infra#9", "acme/infra#11", "acme/infra#13"}
            assert "⚑ Critical" in card_text(app, "acme/infra#7") and "⚑" not in card_text(app, "acme/infra#9")
            assert app.current_key() == "card:acme/infra#7" and app.focused is app.query_one("#col-blocked")  # the selection stays
            await pilot.press("P")
            await pilot.pause()
            assert [title for title, _ in lane_board(app)] == ["Critical · 2", "High · 1", "Low · 1", "No priority · 2"]
            assert "⚑" not in card_text(app, "acme/infra#7") and app.focused is app.query_one("#cell-0-blocked")

    asyncio.run(scenario())


def test_tui_down_and_up_walk_a_column_through_the_lanes_skipping_empty_cells(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#13")  # the last card of Todo in the Critical lane

            async def press(key):
                await pilot.press(key)
                await pilot.pause()
                return app.current_key().removeprefix("card:")

            assert await press("down") == "acme/infra#11"  # High has nothing in Todo: on to Low
            assert app.focused is app.query_one("#cell-3-todo")
            assert [await press("down") for _ in range(3)] == ["acme/charts#3", "acme/infra#9", "acme/infra#9"]  # the bottom stays
            assert [await press("up") for _ in range(4)] == ["acme/charts#3", "acme/infra#11", "acme/infra#13", "acme/infra#13"]
            assert await press("end") == "acme/infra#9" and await press("home") == "acme/infra#13"  # across every lane

    asyncio.run(scenario())


def test_tui_left_and_right_stay_in_the_lane_and_go_to_the_nearest_lane_where_that_cell_is_empty(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#13")

            async def press(key):
                await pilot.press(key)
                await pilot.pause()
                return app.current_key().removeprefix("card:")

            assert await press("right") == "acme/infra#14"  # Critical has nothing In Progress: the nearest lane that does, High
            assert await press("right") == "acme/infra#7"  # High has nothing Blocked: Critical
            assert await press("right") == "acme/infra#7"  # Done is empty in every lane: nowhere to go
            assert await press("left") == "acme/infra#14" and await press("left") == "acme/infra#13"
            await select_card(app, pilot, "acme/infra#9")  # No priority, Todo
            assert await press("right") == "acme/infra#14"
            await select_card(app, pilot, "acme/infra#13")
            assert await press("tab") == "acme/infra#14" and await press("tab") == "acme/infra#7"  # tab jumps between columns
            await pilot.press("tab")  # past the last column with a card: on to Unlinked
            assert app.focused is app.query_one("#col-unlinked")

    asyncio.run(scenario())


def test_tui_the_column_headers_stay_put_while_the_lanes_scroll_to_the_selected_card(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 34)) as pilot:  # too short for every lane
            await app.workers.wait_for_complete()
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            head = app.query_one("#header-todo").region
            scroller = app.query_one("#lanes")
            assert scroller.max_scroll_y > 0
            await select_card(app, pilot, "acme/infra#13")
            await pilot.press("end")
            await pilot.pause(0.1)
            assert app.current_key() == "card:acme/infra#9" and scroller.scroll_y > 0
            card = next(it for it in app.query(tui.CardItem) if it.card["key"] == "acme/infra#9")
            assert scroller.region.contains_region(card.region)
            assert app.query_one("#header-todo").region == head

    asyncio.run(scenario())


def test_tui_a_search_for_a_priority_name_shows_its_cards_in_their_lane(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("slash", *"critical")
            await pilot.pause()
            assert lane_board(app) == [("Critical · 2", {"todo": ["acme/infra#13"], "blocked": ["acme/infra#7"]})]

    asyncio.run(scenario())


def test_tui_an_opened_issue_shows_its_sub_issues_in_lanes_by_their_own_priority(priorities, plan, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "team", [*PROJECTS["team"], item("acme/infra", 9, "Assigned but untouched", "Todo", priority="critical")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            assert lane_board(app) == [("High · 1", {"todo": ["acme/infra#11"]}), ("Medium · 1", {"done": ["acme/infra#20"]}), ("No priority · 1", {"todo": ["acme/infra#40"]})]
            assert not app.query("#col-unlinked")

    asyncio.run(scenario())


def test_tui_the_list_view_has_a_priority_cell_and_sorts_by_priority_within_each_group(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("v")
            await pilot.pause()
            assert "Priority" in [str(lb.render()) for lb in app.query_one(".list-head").query(tui.Label)]
            todo = []
            for row in app.query_one("#col-list").children:
                if isinstance(row, tui.GroupRow) and todo:
                    break
                if isinstance(row, tui.CardRow):
                    todo.append((row.card["key"], str(row.query_one(".c-priority", tui.Label).render())))
            assert todo == [("acme/infra#13", "Critical"), ("acme/infra#11", "Low"), ("acme/charts#3", ""), ("acme/infra#9", "")]

    asyncio.run(scenario())


def test_tui_without_a_priority_field_shift_p_says_which_key_to_add():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("P")
            await pilot.pause()
            assert any('priority = "' in str(n.message) for n in app._notifications)
            assert not app.query(".lane") and app.query("#col-todo")

    asyncio.run(scenario())


def test_tui_a_refresh_that_brings_a_new_lane_keeps_the_selected_card_focused(lanes):
    import copy

    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#13")
            data = copy.deepcopy(app.data)
            data["priorities"] = [*data["priorities"], "Someday"]
            next(c for c in data["cards"] if c["key"] == "acme/infra#9")["priority"] = "Someday"
            await app.apply(data)
            await pilot.pause()
            assert [title for title, _ in lane_board(app)][-2:] == ["Someday · 1", "No priority · 1"]
            assert app.current_key() == "card:acme/infra#13" and app.focused.highlighted_child.card["key"] == "acme/infra#13"

    asyncio.run(scenario())


def test_tui_grouped_by_session_state_the_lanes_hold_the_session_columns(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("g")
            await pilot.pause()
            assert lane_board(app) == [
                ("Critical · 2", {"active": ["acme/infra#7"], "backlog": ["acme/infra#13"]}),
                ("High · 1", {"backlog": ["acme/infra#14"]}),
                ("Low · 1", {"backlog": ["acme/infra#11"]}),
                ("No priority · 2", {"active": ["acme/charts#3"], "backlog": ["acme/infra#9"]}),
            ]

    asyncio.run(scenario())


def test_tui_on_a_narrow_terminal_the_lanes_scroll_sideways_with_the_headers_lined_up(lanes, plan):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(100, 50)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")  # its closed sub-issue puts a card in Done
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            box = app.query_one("#columns")
            assert box.has_class("narrow") and box.max_scroll_x > 0
            seen = set()
            for x in (0, box.max_scroll_x):  # the headers scroll sideways with the lanes
                box.scroll_to(x=x, animate=False)
                await pilot.pause(0.1)
                for cell in app.query(tui.LaneCell):
                    if cell.region.height and cell.region.width:
                        head = app.query_one(f"#header-{cell.col}").region
                        assert (cell.region.x, cell.region.width) == (head.x, head.width)
                        seen.add(cell.col)
            assert seen == {"todo", "done"}

    asyncio.run(scenario())


async def press_p(app, pilot, key):
    """Select a card and press p; wait for the dialog to read the options."""
    await select_card(app, pilot, key)
    await pilot.press("p")
    await app.workers.wait_for_complete()
    await pilot.pause()


async def settle(app, pilot):
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_tui_p_moves_card_to_its_new_lane(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await press_p(app, pilot, "acme/infra#11")
            assert isinstance(app.screen, tui.PickPriority)
            options = app.screen.query_one("#priorities", tui.OptionList)
            assert [str(o.prompt).split("  ")[1] for o in options.options] == [*ORDER, "No priority"]
            assert options.highlighted == 3 and "current" in str(options.options[3].prompt)  # Low
            assert options.styles.border_top[0] in ("", "none")  # styled as u's list: no border
            await pilot.press("1")  # a number key picks at once
            await settle(app, pilot)
            assert not isinstance(app.screen, tui.PickPriority)
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_priority_me", "option": "me-critical"}]
            assert lane_board(app)[0] == ("Critical · 3", {"todo": ["acme/infra#11", "acme/infra#13"], "blocked": ["acme/infra#7"]})
            assert [title for title, _ in lane_board(app)] == ["Critical · 3", "High · 1", "No priority · 2"]  # Low is empty now
            # The selection follows the card into its new lane.
            assert app.current_key() == "card:acme/infra#11" and app.focused is app.query_one("#cell-0-todo")
            assert any("acme/infra#11: Low → Critical" in str(n.message) for n in app._notifications)
            assert STATUS_SETS == [] and SPRINT_WRITES == []  # only its priority, nothing else
            await pilot.press("p")  # the keys go on working on it where it is now
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.card["key"] == "acme/infra#11" and app.screen.query_one("#priorities", tui.OptionList).highlighted == 0

    asyncio.run(scenario())


def test_tui_p_no_priority_clears_it_enter_picks_the_highlighted_one_and_esc_cancels(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await press_p(app, pilot, "acme/infra#14")  # High
            await pilot.press("5")  # No priority, the last option
            await settle(app, pilot)
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_14", "field": "PVTSSF_priority_me", "option": None}]
            assert lane_board(app)[-1] == ("No priority · 3", {"todo": ["acme/charts#3", "acme/infra#9"], "progress": ["acme/infra#14"]})

            await press_p(app, pilot, "acme/infra#14")
            options = app.screen.query_one("#priorities", tui.OptionList)
            assert options.highlighted == 4 and "current" in str(options.options[4].prompt)
            await pilot.press("enter")  # the current one: nothing to write
            await settle(app, pilot)
            await press_p(app, pilot, "acme/infra#14")
            await pilot.press("escape")
            await settle(app, pilot)
            assert not isinstance(app.screen, tui.PickPriority) and len(PRIORITY_SETS) == 1

            await press_p(app, pilot, "acme/infra#14")
            await pilot.press("up", "up", "enter")  # Medium, a lane no card was in
            await settle(app, pilot)
            assert PRIORITY_SETS[-1]["option"] == "me-medium" and ("Medium · 1", {"progress": ["acme/infra#14"]}) in lane_board(app)

    asyncio.run(scenario())


def test_tui_p_on_an_issue_on_no_project_adds_it_to_the_first_priority_project(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await press_p(app, pilot, "acme/infra#9")
            assert app.screen.query_one("#priorities", tui.OptionList).highlighted == 4  # No priority
            await pilot.press("2")
            await settle(app, pilot)
            assert SPRINT_WRITES == [("add", {"project": "PVT_me", "content": "I_9"})]
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]
            assert ("High · 2", {"todo": ["acme/infra#9"], "progress": ["acme/infra#14"]}) in lane_board(app)

    asyncio.run(scenario())


def test_tui_p_on_a_closed_issue_says_its_priority_cant_be_set(priorities):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("slash", *"rotated", "enter")
            await pilot.pause()
            assert app.current["key"] == "acme/infra#20"
            await pilot.press("p")
            await pilot.pause()
            assert not isinstance(app.screen, tui.PickPriority) and PRIORITY_SETS == []
            assert any("acme/infra#20 is closed, so its priority can't be set" in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def test_tui_without_a_priority_field_p_says_which_key_to_add():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#7")
            await pilot.press("p")
            await pilot.pause()
            assert not isinstance(app.screen, tui.PickPriority)
            assert any('priority = "<field name>"' in str(n.message) for n in app._notifications)

    asyncio.run(scenario())


def test_tui_p_on_a_sub_issue_moves_only_the_sub_issue(priorities, plan, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "team", [*PROJECTS["team"], item("acme/infra", 9, "Assigned but untouched", "Todo", priority="critical")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            await press_p(app, pilot, "acme/infra#11")
            await pilot.press("4")
            await settle(app, pilot)
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_11", "field": "PVTSSF_priority_me", "option": "me-low"}]
            assert lane_board(app)[-2:] == [("Low · 1", {"todo": ["acme/infra#11"]}), ("No priority · 1", {"todo": ["acme/infra#40"]})]
            assert app.path == ["acme/infra#9"] and tree_card(app.data, "acme/infra#9")["priority"] == "Critical"  # its parent keeps its own

    asyncio.run(scenario())


def test_tui_a_refresh_leaves_the_focus_on_an_empty_column_but_u_takes_it_along_with_the_card(lone_todo):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#11")
            app.query_one("#col-progress").focus()  # empty: the selection stays on acme/infra#11
            await pilot.pause()
            assert shown(app)["progress"] == [] and app.current_key() == "card:acme/infra#11"
            app.signatures.clear()  # every list is redrawn, as when the data changed
            await app.fill_columns()
            await pilot.pause()
            assert app.focused is app.query_one("#col-progress")

            await select_card(app, pilot, "acme/infra#11")
            await pilot.press("u", "3")  # Blocked
            await settle(app, pilot)
            assert app.focused is app.query_one("#col-blocked") and app.current_key() == "card:acme/infra#11"

    asyncio.run(scenario())


def test_tui_p_scrolls_the_lanes_to_the_card_in_its_new_lane(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 30)) as pilot:
            await app.workers.wait_for_complete()
            await press_p(app, pilot, "acme/infra#13")  # Critical, the top lane
            await pilot.press("5")  # No priority, the bottom lane
            await settle(app, pilot)
            await pilot.wait_for_scheduled_animations()
            await pilot.pause(0.1)
            card = next(it for it in app.query(tui.CardItem) if it.card["key"] == "acme/infra#13")
            lanes = app.query_one("#lanes")
            assert lanes.max_scroll_y > 0  # the lanes don't all fit
            assert app.focused is card.parent and lanes.region.contains_region(card.region)

    asyncio.run(scenario())


def test_create_with_priority_sets_it_by_name_on_the_first_priority_project(priorities, capsys):
    core.build_board()  # fills the caches the new issue is patched into
    assert core.main(["create", "Write it down", "--priority", "high"]) == 0
    assert capsys.readouterr().out.strip() == "https://github.com/me/todo/issues/77"
    assert SPRINT_WRITES == [("add", {"project": "PVT_me", "content": "I_77"})]  # no sprint: the CLI has no sprint box
    assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]
    card = every_card(core.build_board())["me/todo#77"]
    assert card["priority"] == "High" and card["priorityItem"] == {"project": "me/1", "itemId": "PVTI_new"}


def test_create_with_an_unknown_priority_fails_before_creating_the_issue(priorities, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    assert core.main(["create", "Write it down", "--priority", "Someday"]) == 1
    assert "project me/1 has no Priority option Someday" in capsys.readouterr().err
    assert not any(a[:3] == ["gh", "issue", "create"] for a in calls) and SPRINT_WRITES == [] and PRIORITY_SETS == []


def test_create_with_a_priority_and_no_priority_project_fails_before_creating_the_issue(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(core, "run", lambda argv, timeout=60, cwd=None: calls.append(argv) or fake_run(argv))
    assert core.main(["create", "Write it down", "--priority", "High"]) == 1
    assert "priority key" in capsys.readouterr().err and calls == []


def test_create_whose_priority_cant_be_set_names_the_created_issue(priorities, monkeypatch, capsys):
    def no_write(query, variables=None):
        if "updateProjectV2ItemFieldValue" in query:
            return {"errors": [{"message": "Resource not accessible"}]}
        return fake_graphql(query, variables)

    monkeypatch.setattr(core, "graphql", no_write)
    assert core.main(["create", "Write it down", "--priority", "High"]) == 1
    captured = capsys.readouterr()
    assert "https://github.com/me/todo/issues/77" in captured.out
    assert "https://github.com/me/todo/issues/77" in captured.err and "Resource not accessible" in captured.err


async def new_issue_dialog(app, pilot, key=None):
    """Select a card (or nothing) and press i."""
    if key:
        await select_card(app, pilot, key)
    await pilot.press("i")
    await pilot.pause()


def test_tui_new_issue_priority_defaults_to_lane(lanes, monkeypatch):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await new_issue_dialog(app, pilot, "acme/infra#14")  # in the High lane
            picker = app.screen.query_one("#issue-priority", tui.Select)
            assert picker.value == "High" and picker.region.height == 1  # one row, below the title and body
            assert [str(label) for label, _ in picker._options] == [*ORDER, "No priority"]
            await pilot.press(*"Hot fix", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert SPRINT_WRITES == [("add", {"project": "PVT_me", "content": "I_77"})]  # no sprint project: the first priority project
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]
            await pilot.press("escape")  # no session
            await settle(app, pilot)
            assert ("High · 2", {"todo": ["me/todo#77"], "progress": ["acme/infra#14"]}) in lane_board(app)

            # A card in No priority, or the lanes switched off, gives a new issue no priority, and no write.
            SPRINT_WRITES.clear()
            PRIORITY_SETS.clear()
            await new_issue_dialog(app, pilot, "acme/infra#9")
            assert app.screen.query_one("#issue-priority", tui.Select).value == ""
            await pilot.press("escape")
            await pilot.press("P")
            await new_issue_dialog(app, pilot, "acme/infra#13")  # Critical, but no lanes
            assert app.screen.query_one("#issue-priority", tui.Select).value == ""
            await pilot.press(*"Plain one", "enter")
            await app.workers.wait_for_complete()
            assert SPRINT_WRITES == [] and PRIORITY_SETS == []  # on no project, as before

    asyncio.run(scenario())


def test_tui_new_issue_has_no_priority_picker_without_a_priority_key():
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 45)) as pilot:
            await app.workers.wait_for_complete()
            await new_issue_dialog(app, pilot, "acme/infra#7")
            assert isinstance(app.screen, tui.NewIssue) and not app.screen.query("#issue-priority")

    asyncio.run(scenario())


@pytest.fixture
def sprint_priorities(sprints):
    """The team project is both the first sprint project and the first project with a priority key."""
    core.PROJECTS[1]["priority"] = "Priority"
    PRIORITY_FIELDS["team"] = {"name": "Priority", "options": ORDER}


def test_tui_new_issue_with_a_priority_and_the_sprint_box_ticked_gets_it_on_its_sprint_item(sprint_priorities):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await new_issue_dialog(app, pilot)
            assert app.screen.query_one("#issue-sprint", tui.Checkbox).value is True
            app.screen.query_one("#issue-priority", tui.Select).value = "Medium"
            await pilot.press(*"Planned work", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [kind for kind, _ in SPRINT_WRITES] == ["add", "iteration"]  # added once, into Sprint 15
            assert PRIORITY_SETS == [{"project": "PVT_team", "item": "PVTI_new", "field": "PVTSSF_priority_team", "option": "team-medium"}]

    asyncio.run(scenario())


def test_tui_new_issue_with_a_priority_and_the_sprint_box_unticked_is_added_to_the_first_priority_project_outside_the_sprint(sprint_priorities):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await new_issue_dialog(app, pilot)
            app.screen.query_one("#issue-sprint", tui.Checkbox).value = False
            app.screen.query_one("#issue-priority", tui.Select).value = "High"
            await pilot.press(*"Backlog idea", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert SPRINT_WRITES == [("add", {"project": "PVT_team", "content": "I_77"})]  # no iteration: outside the sprint
            assert PRIORITY_SETS == [{"project": "PVT_team", "item": "PVTI_new", "field": "PVTSSF_priority_team", "option": "team-high"}]
            await pilot.press("escape")
            await settle(app, pilot)
            await pilot.press("s")  # the issues outside the sprint
            await pilot.pause()
            new = every_card(app.data)["me/todo#77"]
            assert new["sprint"] == {"title": "", "state": "none"} and new["priority"] == "High"

    asyncio.run(scenario())


def test_tui_new_sub_issue_gets_its_priority_on_the_opened_issues_project(priorities, plan, monkeypatch):
    from tavla import tui

    monkeypatch.setitem(PROJECTS, "team", [*PROJECTS["team"], item("acme/infra", 9, "Assigned but untouched", "Todo", priority="critical")])

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await select_card(app, pilot, "acme/infra#9")
            await pilot.press("enter")
            await pilot.pause()
            await new_issue_dialog(app, pilot, "acme/infra#11")  # in the High lane of the opened issue
            assert isinstance(app.screen, tui.NewIssue) and app.screen.parent_card["key"] == "acme/infra#9"
            picker = app.screen.query_one("#issue-priority", tui.Select)
            assert picker.value == "High"
            picker.value = "Low"
            await pilot.press(*"Write the runbook", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            # Added once, to the project the opened issue's status comes from, not the first priority project; no sprint.
            assert SPRINT_WRITES == [("add", {"project": "PVT_team", "content": "I_kw77"})]
            assert PRIORITY_SETS == [{"project": "PVT_team", "item": "PVTI_new", "field": "PVTSSF_priority_team", "option": "team-low"}]

    asyncio.run(scenario())


def test_a_new_issue_in_a_sprint_project_with_no_priority_key_gets_its_priority_on_the_first_priority_project(sprints):
    core.PROJECTS[0]["priority"] = "Priority"
    PRIORITY_FIELDS["me"] = {"name": "Priority", "options": ORDER}
    core.build_board()
    issue = core.create_issue("me/todo", "Write it down")
    item = core.add_to_sprint(issue)
    assert core.set_new_priority(issue, "high", item) == "High"
    assert SPRINT_WRITES[1:] == [("iteration", {"project": "PVT_team", "item": "PVTI_new", "field": "PVTIF_sprint", "iteration": "it15"}), ("add", {"project": "PVT_me", "content": "I_77"})]
    assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]


def test_tui_new_issue_priority_is_picked_with_the_keyboard_without_closing_the_dialog(lanes):
    from tavla import tui

    async def scenario():
        app = tui.BoardApp()
        async with app.run_test(size=(190, 60)) as pilot:
            await app.workers.wait_for_complete()
            await new_issue_dialog(app, pilot, "acme/infra#9")  # No priority
            await pilot.press(*"Keyed in", "tab", "tab")  # past the body to the picker
            await pilot.pause()
            picker = app.screen.query_one("#issue-priority", tui.Select)
            assert app.focused is picker
            await pilot.press("enter")  # opens the list
            await pilot.pause()
            await pilot.press("escape")  # closes the list only
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue) and app.screen.query_one("#issue-title", tui.Input).value == "Keyed in"
            await pilot.press("enter", "home", "down", "enter")  # High, the second option
            await pilot.pause()
            assert isinstance(app.screen, tui.NewIssue) and picker.value == "High" and SPRINT_WRITES == []
            await pilot.press("ctrl+s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert PRIORITY_SETS == [{"project": "PVT_me", "item": "PVTI_new", "field": "PVTSSF_priority_me", "option": "me-high"}]

    asyncio.run(scenario())
