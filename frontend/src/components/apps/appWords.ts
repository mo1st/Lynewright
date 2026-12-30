import type { AppEvent, AppSummary } from "../../api/apps";
import type { BadgeTone } from "../ui";

const WORDS: Record<string, [string, BadgeTone]> = {
  draft: ["Has questions", "warning"], waiting_for_approval: ["Waits for your yes", "warning"], queued: ["Waits its turn", "info"], building: ["Being built", "info"], built: ["Built", "info"],
  starting: ["Starting", "info"], running: ["Running", "success"], stopped: ["Stopped", "neutral"], failed: ["Failed", "danger"], unhealthy: ["Runs, but has a problem", "warning"], waiting_to_restart: ["Starts again soon", "warning"],
  replaced: ["Earlier version", "neutral"], approved: ["Approved", "info"],
};
export const stateWord = (state: string): string => WORDS[state]?.[0] ?? state.charAt(0).toUpperCase() + state.slice(1).replaceAll("_", " ");
export const stateTone = (state: string): BadgeTone => WORDS[state]?.[1] ?? "neutral";

const EVENTS: Record<string, string> = {
  created: "Added", plan_changed: "Plan changed", commands_changed: "Its functions changed", files_changed: "Files changed", settings_changed: "Settings changed", approved: "Approved", moved: "Moved to another computer", started: "Started",
  rolled_back: "Went back to an earlier version", stop_asked: "Asked to stop", restarted: "Started again", connected: "Can be used in lines", helper_removed: "Its computer was disconnected", connect_failed: "Could not be connected to lines", kept_previous: "The earlier version kept running", replaced: "The new version took over",
};
export const eventWord = (event: AppEvent): string => EVENTS[event.kind] ?? stateWord(event.kind);
export const sourceWord = (app: Pick<AppSummary, "source">): string => app.source.kind === "github" ? `From ${app.source.ref.replace(/^https?:\/\/(www\.)?/, "")}` : app.source.kind === "starter" ? "Made from a starter" : "Made from files";
export const when = (seconds: number): string => new Date(seconds * 1000).toLocaleString();
/** Apps that can be started: they were built once and do not run. */
export const canStart = (app: AppSummary) => Boolean(app.current_version) && ["stopped", "failed"].includes(app.state);
export const canStop = (app: AppSummary) => ["running", "unhealthy", "starting", "waiting_to_restart"].includes(app.state);
