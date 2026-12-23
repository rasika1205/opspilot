/** Calls to the backend, and the shape of what it answers. */

export type Status = "running" | "awaiting_approval" | "executing" | "completed" | "rejected" | "failed";
export type Category = "critical" | "bug" | "feature" | "question" | "other";

export interface WorkflowSummary {
  id: string;
  request: string;
  status: Status;
  dry_run: boolean;
  created_at: string;
  updated_at: string;
}

export interface PlanItem {
  issue_number: number;
  title: string;
  category: Category;
  rank: number;
  severity: number;
  effort: number;
  reason: string;
  related_prs: number[];
}

export interface ProposedAction {
  key: string;
  step: string;
  title: string;
  body: string;
  labels: string[];
}

export interface Proposal {
  request: { capacity: number; focus: string; constraints: string[]; note: string };
  repository: string;
  issue_titles: Record<string, string>;
  analysis: {
    duplicate_groups: { primary: number; duplicates: number[]; unsure: number[] }[];
    related_prs: Record<string, number[]>;
  };
  plan: { items: PlanItem[]; excluded: Record<string, string> };
  review: { passed: boolean; problems: string[] };
  actions: ProposedAction[];
  notes: string[];
}

export interface ActionResult {
  key: string;
  title: string;
  status: "done" | "dry_run" | "failed";
  issue_number: number | null;
  issue_url: string | null;
  recovered: boolean;
}

export interface Workflow extends WorkflowSummary {
  proposal: Proposal | null;
  result: { message: string; actions: ActionResult[] } | null;
  error: string | null;
  approval: {
    decision: "approve" | "reject";
    comment: string;
    actions: string[] | null;
    decided_at: string;
  } | null;
}

export interface HistoryEntry {
  kind: "step" | "agent" | "tool" | "approval" | "action";
  name: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  input: unknown;
  output: unknown;
  error: string | null;
  tokens: number | null;
}

/** Only the status, if the server needs an API key and did not get it. */
export interface Health {
  repository?: string;
  /** The agent services that are running, or null if the server cannot tell. */
  agents?: { model: string; missing_settings: string[] }[] | null;
}

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

const KEY = "opspilot-api-key";
export const saveApiKey = (key: string) => sessionStorage.setItem(KEY, key);

async function call<T>(path: string, options: { body?: unknown; post?: boolean; signal?: AbortSignal } = {}) {
  const headers: Record<string, string> = {};
  const key = sessionStorage.getItem(KEY);
  if (key) headers["X-API-Key"] = key;
  if (options.body !== undefined) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(path, {
      method: options.post ? "POST" : "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
    });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError(0, "The OpsPilot server does not answer. Is it still running?");
  }
  if (!response.ok) {
    const detail = await response.json().then(
      (answer) => answer.detail,
      () => null,
    );
    throw new ApiError(
      response.status,
      typeof detail === "string" ? detail : `The server could not do this (error ${response.status}).`,
    );
  }
  return (await response.json()) as T;
}

const at = (id: string) => `/workflows/${encodeURIComponent(id)}`;

export const getHealth = (signal: AbortSignal) => call<Health>("/health", { signal });
export const getWorkflows = (signal: AbortSignal) => call<WorkflowSummary[]>("/workflows", { signal });

/** A workflow and its history. The history comes second, so a finished workflow never lacks its last steps. */
export async function getWorkflow(id: string, signal: AbortSignal) {
  const workflow = await call<Workflow>(at(id), { signal });
  const history = await call<HistoryEntry[]>(`${at(id)}/history`, { signal });
  return { workflow, history };
}

export const startWorkflow = (request: string, dryRun: boolean) =>
  call<Workflow>("/workflows", { post: true, body: { request, dry_run: dryRun } });

export const decide = (id: string, decision: "approve" | "reject", comment: string, actions?: string[]) =>
  call<Workflow>(`${at(id)}/approve`, { post: true, body: { decision, comment, actions } });

export const retry = (id: string) => call<Workflow>(`${at(id)}/retry`, { post: true });
