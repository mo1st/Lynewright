import { useState } from "react";
import { describeApiError } from "../../api/client";
import { healthApi } from "../../api/healthClient";
import { useToast } from "../ui";

export function useMuting(done: () => Promise<unknown>) {
  const { addToast } = useToast();
  const [busy, setBusy] = useState("");
  async function change(key: string, action: () => Promise<unknown>, message: string) {
    setBusy(key);
    try { await action(); await done(); addToast({ tone: "success", message }); }
    catch (caught) { addToast({ tone: "danger", message: describeApiError(caught, "It could not be changed.") }); }
    finally { setBusy(""); }
  }
  return {
    busy,
    mute: (checkId: string, target: string, hours: number | null) => change(`${checkId}:${target}`, () => healthApi.mute(checkId, target, hours), "Muted."),
    unmute: (checkId: string, target: string) => change(`${checkId}:${target}`, () => healthApi.unmute(checkId, target), "Turned on again."),
  };
}
