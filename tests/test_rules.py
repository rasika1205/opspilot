"""The steps without a model: they decide what goes into a sprint, so they get their own tests."""

import pytest

from backend import deterministic as rules
from backend.schemas import (
    Estimate,
    Estimates,
    Issue,
    IssueFinding,
    IssueFindings,
    PullRequest,
    SprintRequest,
)


def issue(number: int, title: str = "", labels: tuple[str, ...] = (), **more) -> Issue:
    return Issue(number=number, title=title or f"Issue {number}", labels=list(labels), **more)


def finding(number: int, category: str = "bug", same_as: int | None = None, **more) -> IssueFinding:
    given = {"most_alike": same_as, "same_problem": "yes" if same_as else "no", "needs_info": False} | more
    return IssueFinding(issue_number=number, problem="It crashes", category=category, **given)


def analyse(issues, findings=(), pulls=()):
    return rules.analyse(issues, list(pulls), IssueFindings(findings=list(findings)))


def plan(issues, analysis, estimates=(), capacity=5, focus="everything"):
    request = SprintRequest(intent="sprint_planning", capacity=capacity, focus=focus)
    given = [Estimate(issue_number=n, severity=s, effort=e, reason="r") for n, s, e in estimates]
    return rules.build_plan(issues, analysis, request, Estimates(estimates=given))


# ---- duplicates ----------------------------------------------------------------------------


def test_exact_duplicates_ignore_case_and_spaces():
    issues = [issue(3, "login  BROKEN "), issue(1, "Login broken"), issue(2, "Logout broken")]
    assert [(g.primary, g.duplicates) for g in rules.find_exact_duplicates(issues)] == [(1, [3])]


@pytest.mark.parametrize(
    "pairs",
    [
        [(2, 1), (3, 2)],  # a chain
        [(3, 1), (2, 1), (3, 2)],  # everything with everything
        [(1, 3), (2, 3)],  # the model names the newest as the one to keep
        [(1, 2), (2, 3), (3, 1)],  # a circle
    ],
)
def test_linked_duplicates_become_one_group_and_the_oldest_stays(pairs):
    analysis = analyse([issue(1), issue(2), issue(3)], [finding(a, same_as=b) for a, b in pairs])
    assert [(g.primary, g.duplicates, g.reason) for g in analysis.duplicate_groups] == [
        (1, [2, 3], "It crashes")
    ]


def test_most_alike_is_not_yet_the_same():
    alike = finding(2, same_as=1, same_problem="no")
    assert analyse([issue(1), issue(2)], [finding(1), alike]).duplicate_groups == []


def test_a_maybe_is_passed_on_as_a_maybe():
    issues = [issue(1), issue(2), issue(3, "Issue 1"), issue(4)]
    maybe = finding(2, same_as=1, same_problem="maybe")
    analysis = analyse(issues, [finding(1), maybe, finding(4, same_as=2)])
    planned = plan(issues, analysis)
    assert [(g.duplicates, g.unsure) for g in analysis.duplicate_groups] == [([2, 3, 4], [2, 4])]
    assert planned.excluded == {
        2: "Maybe a duplicate of #1",
        3: "Duplicate of #1",
        4: "Maybe a duplicate of #1",
    }
    triage = rules.propose_actions("w", issues, analysis, planned)[1].body
    assert "#2: maybe the same as #1" in triage and "#3: same as #1" in triage
    sure = analyse(issues, [maybe, finding(2, same_as=1)])
    assert [(g.duplicates, g.unsure) for g in sure.duplicate_groups] == [([2, 3], [])]


@pytest.mark.parametrize(
    ("vague", "same_problem", "copies", "needs_info"),
    [
        (1, "yes", [], [1]),  # a clear issue does not disappear behind a vague one
        (1, "maybe", [], [1]),
        (2, "yes", [2], []),  # nobody has to ask for details that another issue has
        (2, "maybe", [], [2]),  # the details would settle it
        (0, "maybe", [2], []),
    ],
)
def test_vague_issues_and_near_duplicates(vague, same_problem, copies, needs_info):
    first = finding(1, needs_info=vague == 1)
    second = finding(2, same_as=1, same_problem=same_problem, needs_info=vague == 2)
    analysis = analyse([issue(1), issue(2)], [first, second])
    assert [n for g in analysis.duplicate_groups for n in g.duplicates] == copies
    assert analysis.needs_info == needs_info


def test_duplicates_the_model_made_up_are_ignored():
    made_up = [finding(2, same_as=99), finding(99, same_as=1), finding(1, same_as=1), finding(1, same_as=0)]
    assert analyse([issue(1), issue(2)], made_up).duplicate_groups == []


# ---- categories -------------------------------------------------------------------------------


def test_a_label_beats_the_model():
    issues = [issue(1, labels=("Bug",)), issue(2, labels=("enhancement", "critical")), issue(3)]
    judged = [finding(1, "feature"), finding(2, "feature"), finding(3, "question"), finding(99)]
    assert analyse(issues, judged).category == {1: "bug", 2: "critical", 3: "question"}


def test_a_label_on_a_duplicate_counts_for_the_original():
    issues = [issue(3), issue(9, labels=("bug",))]
    assert analyse(issues, [finding(3, "feature"), finding(9, same_as=3)]).category[3] == "bug"


def test_an_issue_the_model_forgot_is_still_there():
    issues = [issue(1), issue(2)]
    analysis = analyse(issues, [finding(1)])
    assert analysis.category == {1: "bug", 2: "other"}
    assert [i.issue_number for i in plan(issues, analysis).items] == [1, 2]


@pytest.mark.parametrize(
    ("label", "suspicious"),
    [
        ((), [2]),  # the text may have talked the model into "critical"
        (("bug",), [2]),
        (("critical",), []),  # a person has seen it
    ],
)
def test_an_issue_that_gives_orders_is_set_aside(label, suspicious):
    issues = [issue(1), issue(2, labels=label), issue(3)]
    judged = [
        finding(1),
        finding(2, "critical", same_as=1, suspicious=True, needs_info=True),
        finding(3, same_as=2),
    ]
    analysis = analyse(issues, judged)
    assert (analysis.suspicious, analysis.needs_info, analysis.duplicate_groups) == (suspicious, [], [])
    result = plan(issues, analysis)
    assert (2 in result.excluded) == bool(suspicious)
    assert {1, 3} <= {i.issue_number for i in result.items}
    triage = rules.propose_actions("w", issues, analysis, result)[-1].body
    assert ("- [ ] #2: its text gives orders to AI agents" in triage) == bool(suspicious)


def test_critical_issues_are_never_put_off_as_vague():
    issues = [issue(1, labels=("critical",)), issue(2)]
    judged = [finding(1, needs_info=True), finding(2, needs_info=True)]
    assert analyse(issues, judged).needs_info == [2]


# ---- pull requests ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Fixes #5", True),
        ("this closes: #5.", True),
        ("Resolved #5\n", True),
        ("See #5", False),
        ("Fixes #55", False),
        ("prefixes #5", False),
        ("Fixes other/repository#5", False),
        ("", False),
    ],
)
def test_pull_requests_that_close_an_issue(text, found):
    pulls = [PullRequest(number=12, title="A change", body=text)]
    assert analyse([issue(5)], pulls=pulls).related_prs == ({5: [12]} if found else {})


# ---- the plan ---------------------------------------------------------------------------------


def test_order_is_severity_tier_then_value_then_age():
    issues = [issue(n) for n in range(1, 8)]
    kinds = {1: "feature", 2: "bug", 3: "critical", 4: "other", 5: "bug", 6: "bug", 7: "critical"}
    analysis = analyse(issues, [finding(n, kind) for n, kind in kinds.items()])
    estimates = [(1, 5, 1), (2, 4, 4), (3, 1, 5), (4, 5, 1), (5, 4, 2), (6, 2, 1), (7, 5, 1)]
    made = plan(issues, analysis, estimates, capacity=6)
    assert [i.issue_number for i in made.items] == [7, 3, 5, 6, 2, 4]
    assert [i.rank for i in made.items] == [1, 2, 3, 4, 5, 6]
    assert made.items[1].severity == 5  # critical is critical, whatever the model estimates
    assert made.excluded == {1: "Did not fit: the sprint holds 6"}


def test_impossible_estimates_are_corrected():
    issues = [issue(1), issue(2)]
    made = plan(issues, analyse(issues, [finding(1), finding(2)]), [(1, 99, 0)])
    assert [(i.severity, i.effort) for i in made.items] == [(5, 1), (3, 3)]
    assert "no estimate" in made.items[1].reason


def test_focus_and_our_own_issues():
    issues = [issue(1), issue(2), issue(3, "Sprint plan", created_by_opspilot=True)]
    analysis = analyse(issues, [finding(1, "feature"), finding(2)])
    assert plan(issues, analysis, focus="bugs").excluded == {
        1: "Outside the focus on bugs",
        3: "Created by OpsPilot",
    }
    assert [i.issue_number for i in plan(issues, analysis, focus="features").items] == [1]


@pytest.mark.parametrize("empty", ["", " ", "None", "N/A", "none.", "null", None])
def test_nothing_is_left_out_for_no_reason(empty):
    given = {"issue_number": 1, "severity": 3, "effort": 3, "reason": "r"}
    assert Estimate(**given, leave_out=empty).leave_out == ""
    assert Estimate(**given, leave_out=" Needs a week ").leave_out == "Needs a week"


@pytest.mark.parametrize(("asked", "used"), [(0, 1), (-3, 1), (7, 7), (500, 20)])
def test_capacity_has_limits(asked, used):
    assert rules.clean_request(SprintRequest(intent="sprint_planning", capacity=asked)).capacity == used


# ---- texts for GitHub ---------------------------------------------------------------------------


def test_the_same_action_always_has_the_same_key():
    key = rules.action_key("workflow", "sprint_plan", "Title")
    assert key == rules.action_key("workflow", "sprint_plan", "Title")
    others = [
        ("other", "sprint_plan", "Title"),
        ("workflow", "triage", "Title"),
        ("workflow", "sprint_plan", "T"),
    ]
    assert key not in [rules.action_key(*other) for other in others]


@pytest.mark.parametrize(
    ("text", "forbidden"),
    [
        ("<!<!---- hidden -->", "<"),
        ("<img src=x onerror=alert(1)>", "<"),
        ("[click here](http://evil.example)", "]("),
        ("![pixel](http://evil.example/x.png)", "]("),
        ("line\n- [ ] #1: a made-up task", "\n"),
        ("thanks @everyone", " @"),
        ("ask @some-org/team", " @"),
    ],
)
def test_text_from_a_model_cannot_do_anything_on_github(text, forbidden):
    assert forbidden not in rules.safe_text(text)


def test_nothing_to_plan_and_nothing_to_tidy_up_means_no_actions():
    issues = [issue(1, "Sprint plan", created_by_opspilot=True)]
    analysis = analyse(issues)
    assert rules.propose_actions("workflow", issues, analysis, plan(issues, analysis)) == []
