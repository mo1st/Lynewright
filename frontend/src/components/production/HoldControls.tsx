import { useId, useState, type FormEvent } from "react";
import { Pause, Play } from "lucide-react";
import type { HoldState } from "../../api/productionLinesClient";
import { Badge, Banner, Button, Dialog, FormField, Input, Stack, Switch } from "../ui";

/** "On hold" next to a status. A held run keeps its own status, so this never replaces it. */
export function HeldBadge({ state }: { state: HoldState }) {
  return state.held ? <Badge tone="warning">On hold</Badge> : null;
}

/** A person's name; a bare account number means nothing to a reader. */
function heldBy(name: string | undefined) { return !name || /^\d+$/.test(name) ? "someone" : name === "You" ? "you" : name; }

export function HeldBanner({ state, subject }: { state: HoldState; subject: "run" | "line" }) {
  if (!state.held) return null;
  const who = state.hold_source === "automatic" ? "Held automatically" : state.hold_source === "line" ? "Held with its line" : `Held by ${heldBy(state.held_by)}`;
  const since = state.held_at ? ` since ${new Date(state.held_at * 1000).toLocaleString()}` : "";
  const reason = /[.!?]$/.test(state.hold_reason ?? "") ? state.hold_reason : `${state.hold_reason}.`;
  return <Banner tone="warning" title={`This ${subject} is on hold`}>
    {reason} {who}{since}. {subject === "run" ? "A stage that already started finishes; nothing new starts until the release." : "New runs are created, but wait until the release."}
  </Banner>;
}

/** One button that holds (asking for the reason) or releases. */
export function HoldButton({ state, subject, busy, error, onHold, onRelease }: {
  state: HoldState; subject: "run" | "line"; busy: boolean; error: string;
  onHold: (reason: string, includeActive: boolean) => Promise<boolean>; onRelease: () => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false); const [reason, setReason] = useState(""); const [includeActive, setIncludeActive] = useState(false);
  if (state.held) return <Button variant="secondary" onClick={onRelease} busy={busy} icon={<Play size={16} />}>Release</Button>;
  const close = () => { if (!busy) setOpen(false); };
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (reason.trim() && await onHold(reason.trim(), includeActive)) { setOpen(false); setReason(""); setIncludeActive(false); }
  }
  return <>
    <Button variant="secondary" onClick={() => setOpen(true)} busy={busy} icon={<Pause size={16} />}>Hold</Button>
    <Dialog open={open} title={`Hold this ${subject}?`} onClose={close}
      description={subject === "run" ? "The stage that is working finishes and its result is kept. No further stage starts until you release the run." : "New runs are still created, but wait at their first stage until you release the line."}
      footer={<><Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button><Button type="submit" form={`${id}-form`} busy={busy} disabled={!reason.trim()}>Hold {subject}</Button></>}>
      <form id={`${id}-form`} onSubmit={(event) => void submit(event)}><Stack>
        <FormField label="Reason" htmlFor={`${id}-reason`} required><Input id={`${id}-reason`} value={reason} maxLength={500} required onChange={(event) => setReason(event.target.value)} /></FormField>
        {subject === "line" ? <Switch label="Also hold the runs that are active now" checked={includeActive} onChange={setIncludeActive} /> : null}
        {error ? <p className="form-error" role="alert">{error}</p> : null}
      </Stack></form>
    </Dialog>
  </>;
}
