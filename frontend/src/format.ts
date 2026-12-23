import type { HistoryEntry, Status } from "./api";

export const STATUS: Record<Status, string> = {
  running: "Planning",
  awaiting_approval: "Needs your approval",
  executing: "Writing to GitHub",
  completed: "Done",
  rejected: "Rejected",
  failed: "Failed",
};

export const isActive = (status: Status) => status === "running" || status === "executing";

export const NAMES: Record<string, string> = {
  coordinator: "Coordinator",
  issue_agent: "Issue Agent",
  planning_agent: "Planning Agent",
  review_agent: "Review Agent",
  route_request: "Check the request",
  read_repository: "Read the repository",
  check_findings: "Check the findings",
  make_plan: "Rank and cut to size",
  check_review: "Act on the review",
  route_decision: "Pass on the decision",
  execute: "Write to GitHub",
  close: "Close without writing",
  decline: "Decline the request",
};

export const plural = (n: number, word: string) => `${n.toLocaleString("en")} ${word}${n === 1 ? "" : "s"}`;

export const clock = (time: string) =>
  new Date(time).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

export function when(time: string): string {
  const date = new Date(time);
  const today = new Date().toDateString() === date.toDateString();
  const hour = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return today ? hour : `${date.toLocaleDateString([], { day: "numeric", month: "short" })}, ${hour}`;
}

export function duration(entry: HistoryEntry): string {
  if (!entry.finished_at) return "";
  const seconds = (Date.parse(entry.finished_at) - Date.parse(entry.started_at)) / 1000;
  if (seconds < 0.1) return "";
  return seconds < 60 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

export const issueUrl = (repository: string, number: number) =>
  `https://github.com/${repository}/issues/${number}`;
