/** Test data shared by the assistant screens. */
import type { Approval, ApprovalPreferences, PermissionGuide } from "../api/assistantsClient";

export const guide: PermissionGuide = {
  areas: [
    { id: "system", label: "System", description: "Platform information.", permissions: [{ id: "system:read", label: "See system information", level: "read", read_only: true }] },
    { id: "projects", label: "Projects", description: "Projects and settings.", permissions: [{ id: "projects:create", label: "Create projects", level: "powerful", read_only: false }] },
    { id: "vps", label: "Server", description: "The server Lynewright runs on.", permissions: [{ id: "vps:patch", label: "Change server files", level: "powerful", read_only: false }] },
    { id: "social", label: "Social accounts", description: "Connected social accounts.", permissions: [{ id: "social:publish", label: "Publish", level: "powerful", read_only: false }] },
  ],
  presets: [
    { id: "read_only", label: "Read only", description: "Looks and changes nothing.", permissions: ["system:read"] },
    { id: "everything", label: "Everything", description: "Every feature.", permissions: ["projects:create", "social:publish", "system:read", "vps:patch"] },
  ],
};

export const approval = (over: Partial<Approval> = {}): Approval => ({
  id: "q1", project_id: "p1", state: "waiting", assistant: "Claude", question: "Delete this line?\nLine: Sample line",
  asked_at: "2026-10-26T10:00:00Z", open_until: "2026-10-26T10:30:00Z", answered_at: null, usable_until: null,
  answered_by: "", reason: "", outcome: "", can_answer_here: true, why_not: "", ...over,
});

const choices: ApprovalPreferences["choices"] = [
  { value: "auto", label: "Automatic", description: "Ask in the app, else in Telegram." },
  { value: "client", label: "In the assistant's app", description: "Ask in the app first." },
  { value: "telegram", label: "In Telegram", description: "Ask in Telegram." },
  { value: "telegram_enforced", label: "Only in Telegram", description: "Only a tap counts." },
];

export const preferences = (over: Partial<ApprovalPreferences> = {}): ApprovalPreferences => ({
  choices, workspace: { channel: null },
  projects: [{ id: "p1", name: "Studio", channel: null, telegram_ready: true }, { id: "p2", name: "Office", channel: null, telegram_ready: false }],
  clients: [{ id: "c1", name: "Claude", kind: "app", channel: null }],
  times: { approval_open_minutes: 30, approval_use_minutes: 60 }, ...over,
});
