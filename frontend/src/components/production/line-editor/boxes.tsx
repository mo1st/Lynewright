// The boxes of the line editor. The lesson they all follow: what a person types comes back from the
// parent as a new value, and writing it into the box again would move the cursor or lose a half
// written number. So each box keeps its own text, and takes over a value only when it is not its own.
import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, X } from "lucide-react";
import { IconButton } from "../../ui/Button";
import { Input, Select, Textarea } from "../../ui/FormControls";
import { Field } from "./scope";
import styles from "./LineEditor.module.css";

/** Text of a box for a value that is not text. `pass` hands a value on without writing it into the box again. */
export function useTypedText<T>(value: T, show: (value: T) => string): [string, (text: string) => void, (value: T) => void] {
  const [text, setText] = useState(() => show(value));
  const own = useRef(value);
  const latestShow = useRef(show);
  latestShow.current = show;
  useEffect(() => {
    if (Object.is(own.current, value)) return;
    own.current = value;
    setText(latestShow.current(value));
  }, [value]);
  return [text, setText, (next) => { own.current = next; }];
}

const showNumber = (value: number | undefined) => value === undefined ? "" : String(value);
export function NumberField({ label, value, onChange, help, error, required, min, max, whole = false, placeholder, ariaLabel }: {
  label: string; value: number | undefined; onChange: (value: number | undefined) => void; help?: string; error?: string; required?: boolean; min?: number; max?: number; whole?: boolean; placeholder?: string; ariaLabel?: string;
}) {
  const [text, setText, pass] = useTypedText(value, showNumber);
  const unfinished = text.trim() !== "" && !Number.isFinite(Number(text.trim().replace(",", ".")));
  const range = min !== undefined && max !== undefined ? `From ${min} to ${max}.` : undefined;
  return <Field label={label} help={[help, range].filter(Boolean).join(" ") || undefined} error={error ?? (unfinished ? "Write a number, for example 5." : undefined)} required={required}>{(control) =>
    // Not type="number": that box answers with nothing while a number is half written.
    <Input {...control} aria-label={ariaLabel} type="text" inputMode={whole ? "numeric" : "decimal"} value={text} placeholder={placeholder} onChange={(event) => {
      setText(event.target.value);
      const typed = event.target.value.trim().replace(",", ".");
      const next = typed === "" ? undefined : Number(typed);
      if (next !== undefined && !Number.isFinite(next)) return;
      pass(next); onChange(next);
    }} />}</Field>;
}

const UNITS = [{ name: "seconds", size: 1 }, { name: "minutes", size: 60 }, { name: "hours", size: 3600 }, { name: "days", size: 86400 }];
const unitOf = (seconds: number | undefined, usual: number) => !seconds ? usual : [...UNITS].reverse().find((unit) => seconds % unit.size === 0)?.size ?? 1;
/** A number of seconds, written as minutes, hours or days. */
export function DurationField({ label, value, onChange, help, error, usual = 60, placeholder = "" }: {
  label: string; value: number | undefined; onChange: (value: number | undefined) => void; help?: string; error?: string; usual?: number; placeholder?: string;
}) {
  const [unit, setUnit] = useState(() => unitOf(value, usual));
  const own = useRef(value);
  const amountOf = (seconds: number | undefined, size: number) => seconds === undefined ? "" : String(seconds / size);
  const [text, setText] = useState(() => amountOf(value, unit));
  useEffect(() => {
    if (own.current === value) return;
    own.current = value;
    const size = unitOf(value, usual);
    setUnit(size); setText(amountOf(value, size));
  }, [usual, value]);
  const pass = (typed: string, size: number) => {
    const clean = typed.trim().replace(",", ".");
    const next = clean === "" ? undefined : Number(clean) * size;
    if (next !== undefined && !Number.isFinite(next)) return;
    own.current = next; onChange(next);
  };
  return <Field label={label} help={help} error={error}>{(control) => <div className={styles.pair}>
    <Input {...control} type="text" inputMode="decimal" value={text} placeholder={placeholder} onChange={(event) => { setText(event.target.value); pass(event.target.value, unit); }} />
    <Select aria-label={`${label}: unit`} value={unit} onChange={(event) => { const size = Number(event.target.value); setUnit(size); pass(text, size); }}>{UNITS.map((item) => <option key={item.size} value={item.size}>{item.name}</option>)}</Select>
  </div>}</Field>;
}

/** A JSON box that keeps what is typed, also while it is not complete, and passes on every valid value. */
export function JsonBox({ label, value, placeholder, onValue, rows = 4 }: { label: string; value: unknown; placeholder?: string; onValue: (value: unknown) => void; rows?: number }) {
  const [invalid, setInvalid] = useState(false);
  const [text, setText, pass] = useTypedText(value, (next) => next == null ? "" : JSON.stringify(next, null, 2));
  const passOn = (next: unknown) => { pass(next); setInvalid(false); onValue(next); };
  // A value from outside is always complete.
  useEffect(() => { setInvalid((current) => { if (!current) return current; try { JSON.parse(text); return false; } catch { return text.trim() !== ""; } }); }, [text]);
  return <><Textarea aria-label={`${label} JSON`} invalid={invalid} className={styles.json} rows={rows} value={text} placeholder={placeholder} onChange={(event) => {
    setText(event.target.value);
    if (!event.target.value.trim()) return passOn(undefined);
    let parsed: unknown;
    try { parsed = JSON.parse(event.target.value); } catch { setInvalid(true); return; }
    passOn(parsed);
  }} />{invalid ? <small role="status">This is not complete JSON yet. The last complete value is kept.</small> : null}</>;
}

const same = (left: unknown, right: unknown) => left === right || JSON.stringify(left ?? {}) === JSON.stringify(right ?? {});
/** Rows made from a value. A row that cannot be stored yet, such as one without a name, stays on the screen. */
export function useRows<V, R>(value: V, read: (value: V) => R[], write: (rows: R[], value: V) => V, onChange: (value: V) => void): [R[], (rows: R[]) => void] {
  const [rows, setRows] = useState(() => read(value));
  const [seen, setSeen] = useState(value);
  if (!same(seen, value)) { setSeen(value); setRows(read(value)); }
  return [rows, (next) => { const result = write(next, value); setRows(next); setSeen(result); onChange(result); }];
}
export function moved<T>(items: T[], index: number, offset: number): T[] {
  const next = [...items];
  [next[index], next[index + offset]] = [next[index + offset], next[index]];
  return next;
}
/** The buttons beside one entry of a list. */
export function EntryButtons({ name, index, count, onMove, onRemove }: { name: string; index: number; count: number; onMove?: (offset: number) => void; onRemove: () => void }) {
  return <span className={styles.entryButtons}>
    {onMove && count > 1 ? <><IconButton label={`Move ${name} up`} disabled={index === 0} onClick={() => onMove(-1)}><ArrowUp size={16} aria-hidden="true" /></IconButton>
      <IconButton label={`Move ${name} down`} disabled={index === count - 1} onClick={() => onMove(1)}><ArrowDown size={16} aria-hidden="true" /></IconButton></> : null}
    <IconButton label={`Remove ${name}`} onClick={onRemove}><X size={16} aria-hidden="true" /></IconButton>
  </span>;
}
/** A one line box for a name. */
export function NameField({ label, value, onChange, error, placeholder, ariaLabel }: { label: string; value: string; onChange: (value: string) => void; error?: string; placeholder?: string; ariaLabel?: string }) {
  return <Field label={label} error={error}>{(control) => <Input {...control} aria-label={ariaLabel} value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />}</Field>;
}
export const usedTwice = (rows: Array<{ name: string }>, index: number) => rows[index].name && rows.findIndex((row) => row.name === rows[index].name) < index ? "This name is used above. Only the first one counts." : undefined;
