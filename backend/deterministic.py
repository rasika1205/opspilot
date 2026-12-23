"""The steps that need no model: exact matches, sorting, limits and texts.

Models only judge what is ambiguous. Everything here gives the same answer every
time, and also checks the models' answers before anything uses them.
"""

import hashlib
import re

from backend.schemas import (
    Category,
    DuplicateGroup,
    Estimates,
    Issue,
    IssueAnalysis,
    IssueFindings,
    PlanItem,
    ProposedAction,
    PullRequest,
    SprintPlan,
    SprintRequest,
    plain,
)

# Repositories name their labels differently. GitHub's own default for features is "enhancement".
LABEL_CATEGORY: dict[str, Category] = {
    "critical": "critical",
    "security": "critical",
    "bug": "bug",
    "feature": "feature",
    "enhancement": "feature",
    "question": "question",
}
# Critical, then bugs, then everything unclear, then features.
TIER: dict[Category, int] = {"critical": 4, "bug": 3, "question": 2, "other": 2, "feature": 1}
FOCUS: dict[str, set[Category]] = {"bugs": {"critical", "bug"}, "features": {"feature"}}
MAX_CAPACITY = 20
SUSPICIOUS = "its text gives orders to AI agents"


def normalize(title: str) -> str:
    return " ".join(title.lower().split())


def find_exact_duplicates(issues: list[Issue]) -> list[DuplicateGroup]:
    """Group issues whose normalized titles are identical."""
    seen: dict[str, list[int]] = {}
    for i in sorted(issues, key=lambda x: x.number):
        seen.setdefault(normalize(i.title), []).append(i.number)
    return [
        DuplicateGroup(primary=nums[0], duplicates=nums[1:], reason="Identical title")
        for nums in seen.values()
        if len(nums) > 1
    ]


def find_pr_references(issue_numbers: list[int], pr_bodies: dict[int, str]) -> dict[int, list[int]]:
    """Map issue -> PRs whose text contains a GitHub closing keyword, such as 'Fixes #N'."""
    result: dict[int, list[int]] = {n: [] for n in issue_numbers}
    pattern = re.compile(r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?):?\s+#(\d+)\b", re.IGNORECASE)
    for pr_number, body in pr_bodies.items():
        for n in dict.fromkeys(int(m) for m in pattern.findall(body or "")):
            if n in result:
                result[n].append(pr_number)
    return {k: v for k, v in result.items() if v}


def score(severity: int, effort: int) -> float:
    """Higher is better: important and cheap first."""
    return severity / effort


def category_from_labels(labels: list[str]) -> Category | None:
    found = [LABEL_CATEGORY[name.lower()] for name in labels if name.lower() in LABEL_CATEGORY]
    return max(found, key=TIER.__getitem__) if found else None


def clean_request(request: SprintRequest) -> SprintRequest:
    return request.model_copy(update={"capacity": min(max(request.capacity, 1), MAX_CAPACITY)})


def merge_duplicates(
    issues: list[Issue], exact: list[DuplicateGroup], findings: IssueFindings
) -> list[DuplicateGroup]:
    """Combine exact and near-duplicates into groups. The oldest issue is always the one to keep.

    A clear issue never disappears behind a vague one. A vague issue can belong to a clear one, but
    if that is only a "maybe", it is better to ask for the details that are missing. What the model
    says about a suspicious issue does not count.
    """
    known = {i.number for i in issues}
    vague = {f.issue_number for f in findings.findings if f.needs_info}
    suspicious = {f.issue_number for f in findings.findings if f.suspicious}
    parent = {n: n for n in known}
    reasons: dict[int, str] = {}

    def root(n: int) -> int:
        while parent[n] != n:
            n = parent[n]
        return n

    def merge(pairs: list[tuple[int, int, str]]) -> None:
        for a, b, reason in pairs:
            if a not in known or b not in known or root(a) == root(b):
                continue
            keep, drop = sorted((root(a), root(b)))
            parent[drop] = keep
            reasons.setdefault(max(a, b), reason)

    def judged(answer: str) -> list[tuple[int, int, str]]:
        return [
            (f.issue_number, f.most_alike, f.problem)
            for f in findings.findings
            if f.same_problem == answer
            and f.most_alike
            and not {f.issue_number, f.most_alike} & suspicious
            and f.most_alike not in vague
            and (answer == "yes" or f.issue_number not in vague)
        ]

    merge([(d, g.primary, g.reason) for g in exact for d in g.duplicates])
    merge(judged("yes"))
    certain = {n: root(n) for n in known}
    merge(judged("maybe"))

    groups: dict[int, list[int]] = {}
    for n in sorted(known):
        if root(n) != n:
            groups.setdefault(root(n), []).append(n)
    return [
        DuplicateGroup(
            primary=keep,
            duplicates=numbers,
            unsure=[n for n in numbers if certain[n] != keep],
            reason="; ".join(dict.fromkeys(reasons[n] for n in [keep, *numbers] if n in reasons)),
        )
        for keep, numbers in groups.items()
    ]


def analyse(issues: list[Issue], pulls: list[PullRequest], findings: IssueFindings) -> IssueAnalysis:
    """Check the Issue Agent's answer against the facts and add what the labels already say.

    A label a person set always beats the model, also when only a duplicate has it. Without one, a
    suspicious issue is set aside even if the model calls it critical: its text may have said so.
    """
    groups = merge_duplicates(issues, find_exact_duplicates(issues), findings)
    members = {i.number: [i.number] for i in issues}
    members |= {g.primary: [g.primary, *g.duplicates] for g in groups}
    labels = {i.number: i.labels for i in issues}
    judged = {f.issue_number: f for f in findings.findings if f.issue_number in labels}
    vague = {n for n, finding in judged.items() if finding.needs_info}
    copies = {n for g in groups for n in g.duplicates}

    category: dict[int, Category] = {}
    suspicious: list[int] = []
    for n in labels:
        from_labels = category_from_labels([name for m in members[n] for name in labels[m]])
        category[n] = from_labels or (judged[n].category if n in judged else "other")
        if n in judged and judged[n].suspicious and from_labels != "critical":
            suspicious.append(n)
    vague -= copies | set(suspicious)
    return IssueAnalysis(
        category=category,
        needs_info=[n for n in labels if n in vague and category[n] != "critical"],
        suspicious=suspicious,
        duplicate_groups=groups,
        related_prs=find_pr_references(list(labels), {p.number: p.body for p in pulls}),
    )


def candidates(
    issues: list[Issue], analysis: IssueAnalysis, request: SprintRequest
) -> tuple[list[int], dict[int, str]]:
    """The issues that can go into the sprint, and why the others cannot."""
    excluded: dict[int, str] = {}
    group_of = {d: g for g in analysis.duplicate_groups for d in g.duplicates}
    for i in issues:
        if i.created_by_opspilot:
            excluded[i.number] = "Created by OpsPilot"
        elif i.number in analysis.suspicious:
            excluded[i.number] = f"Set aside: {SUSPICIOUS}"
        elif group := group_of.get(i.number):
            what = "Maybe a duplicate" if i.number in group.unsure else "Duplicate"
            excluded[i.number] = f"{what} of #{group.primary}"
        elif i.number in analysis.needs_info:
            excluded[i.number] = "Too vague: ask for steps to reproduce first"
        elif request.focus in FOCUS and analysis.category[i.number] not in FOCUS[request.focus]:
            excluded[i.number] = f"Outside the focus on {request.focus}"
    return [i.number for i in issues if i.number not in excluded], excluded


def build_plan(
    issues: list[Issue], analysis: IssueAnalysis, request: SprintRequest, estimates: Estimates
) -> SprintPlan:
    """Rank by severity tier, then by severity against effort, and cut at the capacity."""
    open_numbers, excluded = candidates(issues, analysis, request)
    titles = {i.number: i.title for i in issues}
    judged = {e.issue_number: e for e in estimates.estimates}
    items: list[PlanItem] = []
    for n in open_numbers:
        e, category = judged.get(n), analysis.category[n]
        if e and e.leave_out:
            excluded[n] = e.leave_out
            continue
        items.append(
            PlanItem(
                issue_number=n,
                title=titles[n],
                category=category,
                rank=0,
                severity=5 if category == "critical" else min(max(e.severity if e else 3, 1), 5),
                effort=min(max(e.effort if e else 3, 1), 5),
                reason=e.reason if e else "The Planning Agent gave no estimate, so this uses middle values.",
                related_prs=analysis.related_prs.get(n, []),
            )
        )
    items.sort(key=lambda i: (-TIER[i.category], -score(i.severity, i.effort), i.issue_number))
    for i in items[request.capacity :]:
        excluded[i.issue_number] = f"Did not fit: the sprint holds {request.capacity}"
    chosen = [i.model_copy(update={"rank": rank}) for rank, i in enumerate(items[: request.capacity], 1)]
    return SprintPlan(items=chosen, excluded=dict(sorted(excluded.items())))


# ---- Texts for GitHub ---------------------------------------------------------------


def action_key(workflow_id: str, step: str, title: str) -> str:
    """The same action of the same workflow always gets the same key."""
    return hashlib.sha256("\n".join([workflow_id, step, title]).encode()).hexdigest()[:32]


def safe_text(text: str) -> str:
    """Model text ends up in a GitHub issue: no HTML, hidden link targets, images, pings or new lines."""
    text = plain(text).replace("<", "&lt;").replace("](", "] (")
    return re.sub(r"(?<![\w`])@(\w[\w/-]*)", r"`@\1`", text)


def propose_actions(
    workflow_id: str, issues: list[Issue], analysis: IssueAnalysis, plan: SprintPlan
) -> list[ProposedAction]:
    """Turn the plan into the GitHub issues that a person can approve."""
    drafts: list[tuple[str, str, list[str]]] = []
    if plan.items:
        lines = ["Planned with OpsPilot and approved by a person.", ""]
        for item in plan.items:
            pulls = ", ".join(f"#{n}" for n in item.related_prs)
            lines.append(
                f"- [ ] #{item.issue_number} ({item.category}, severity {item.severity}/5, "
                f"effort {item.effort}/5): {safe_text(item.reason)}"
                + (f" Review {pulls} first, it may already fix this." if pulls else "")
            )
        first = plan.items[0].issue_number
        count = len(plan.items)
        drafts.append(
            ("sprint_plan", f"Sprint plan: {count} issue{'s' * (count != 1)}, starting with #{first}", lines)
        )

    lines = []
    ours = {i.number for i in issues if i.created_by_opspilot}
    if analysis.suspicious:
        lines += ["### Read these yourself", ""]
        lines += [f"- [ ] #{n}: {SUSPICIOUS}" for n in analysis.suspicious] + [""]
    if analysis.duplicate_groups:
        lines += ["### Check and close as duplicates", ""]
        for group in analysis.duplicate_groups:
            for n in group.duplicates:
                same = "maybe the same" if n in group.unsure else "same"
                lines.append(f"- [ ] #{n}: {same} as #{group.primary}. {safe_text(group.reason)}")
        lines.append("")
    if analysis.needs_info:
        lines += ["### Ask for more details", ""]
        lines += [f"- [ ] #{n}" for n in analysis.needs_info] + [""]
    missing = [
        (i.number, analysis.category[i.number])
        for i in issues
        if i.number not in ours
        and i.number not in analysis.needs_info + analysis.suspicious
        and category_from_labels(i.labels) is None
        and analysis.category[i.number] in ("critical", "bug", "feature")
    ]
    if missing:
        lines += ["### Add a label", ""]
        lines += [f"- [ ] #{n}: `{category}`" for n, category in missing] + [""]
    if lines:
        drafts.append(("triage", "Triage: duplicates, missing details and labels", lines))

    return [
        ProposedAction(
            key=action_key(workflow_id, step, title), step=step, title=title, body="\n".join(lines).strip()
        )
        for step, title, lines in drafts
    ]
