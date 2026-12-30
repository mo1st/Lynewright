// From a sentence to a line or an app: /api/ideas…, see “Ideas” in docs/architecture/apps.md.
// All shapes of the server are here and nowhere else (backend/app/routers/ideas.py, services/ideas.py).
import { apiRequest } from "./client";

export type QuestionChoice = string | { id: string; text: string };
/** One question. Those of the starters come from starter.yaml, those of an idea often have only `id`, `text` and `example`. */
export type IdeaQuestion = {
  id: string; text: string; example?: unknown; help?: string;
  /** text, long_text, number, yes_no, choice, choices, lines, list, table, url, time, timezone, colour or language. */
  type?: string; choices?: QuestionChoice[]; required?: boolean; default?: unknown; limit?: number; of?: string; min?: number; max?: number; whole?: boolean; least?: number; most?: number;
  /** Asked behind “More choices”. */
  more?: boolean;
  /** Only asked when another question has this answer. */
  when?: { question: string; is: unknown };
  columns?: IdeaQuestion[];
};
export type Starter = { id: string; name: string; about: string; kind: "app" | "line"; questions: IdeaQuestion[]; needs?: Array<{ text: string; where?: string }> };
export type IdeaState = "questions" | "proposal" | "building" | "ready" | "failed";
type Made = { kind: "app" | "line"; name: string; id: string };
type Next = "answer" | "approve" | "open" | "";
export type IdeaSummary = { id: string; state: IdeaState; title: string; text: string; makes: Made[]; next: Next; progress: string; error: string; created_at: number; updated_at: number };
export type Idea = IdeaSummary & {
  summary: string[]; questions: IdeaQuestion[];
  needs: Array<{ text: string; where?: string }>; checks: Array<{ text: string; passed: boolean | null }>;
  /** What it may reach. While it is a proposal, `summary` ends with the same sentences. */
  reach: string[]; origin: string;
  /** False while something in `needs` is still missing. */
  can_accept: boolean;
  /** Names exactly what was shown, so that a yes never counts for something else. */
  proposal_sha256: string;
  /** The exact files of the app in the proposal; empty for a line. */
  source_sha256: string;
  /** Why an accepted proposal needs a new yes; empty when it does not. */
  yes_again?: string;
  run_id: string; assistant_text: string;
  /** `by` is there when a person or an assistant did it. */
  events: Array<{ at: number; text: string; by?: string }>;
};
export type Answers = Record<string, unknown>;

/**
 * Why a proposal that already had a yes needs another one: it was repaired after the first try, or it could not be made.
 * The server gives the reason in `yes_again`; the same sentence stands first in `summary`.
 */
export function yesAgain(idea: Idea): string {
  return idea.state === "proposal" ? idea.yes_again ?? "" : "";
}

const BASE = "/api/ideas";
const at = (projectId: string, path = "") => `${BASE}${path}?${new URLSearchParams({ project_id: projectId })}`;
const send = (body: unknown): RequestInit => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const one = (id: string, action = "") => `/${encodeURIComponent(id)}${action}`;

export const ideasApi = {
  /** Ready-made apps, and after them ready-made lines. */
  starters: (projectId: string) => apiRequest<{ starters: Starter[]; lines?: Starter[] }>(at(projectId, "/starters")).then((found) => [...found.starters, ...(found.lines ?? [])]),
  list: (projectId: string) => apiRequest<{ items: IdeaSummary[] }>(at(projectId)).then((found) => found.items),
  create: (projectId: string, body: { text: string; starter?: string; answers?: Answers }) => apiRequest<Idea>(at(projectId), send(body)),
  get: (projectId: string, id: string) => apiRequest<Idea>(at(projectId, one(id))),
  answer: (projectId: string, id: string, answers: Answers) => apiRequest<Idea>(at(projectId, one(id, "/answer")), send({ answers })),
  change: (projectId: string, id: string, text: string) => apiRequest<Idea>(at(projectId, one(id, "/change")), send({ text })),
  accept: (projectId: string, idea: Pick<Idea, "id" | "proposal_sha256" | "source_sha256">) => apiRequest<Idea>(at(projectId, one(idea.id, "/accept")), send({ proposal_sha256: idea.proposal_sha256, source_sha256: idea.source_sha256 })),
};
