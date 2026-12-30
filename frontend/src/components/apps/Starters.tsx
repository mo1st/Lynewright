import { useEffect, useRef, useState } from "react";
import { ArrowLeft, AppWindow, Workflow } from "lucide-react";
import type { Answers, Starter } from "../../api/ideas";
import { plainError } from "../../lib/plainError";
import { Banner, Button, FormField, Input } from "../ui";
import QuestionForm from "./QuestionForm";
import styles from "./Apps.module.css";

/** Ready-made things as cards. After a few questions they only need a look and a yes. `onMake` goes to the next page. */
export default function Starters({ starters, onMake }: { starters: Starter[]; onMake: (starter: Starter, name: string, answers: Answers) => Promise<void> }) {
  const [chosen, setChosen] = useState<Starter | null>(null);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (chosen) heading.current?.focus(); }, [chosen]);
  const make = async (answers: Answers) => {
    if (!chosen) return;
    setBusy(true); setError("");
    try { await onMake(chosen, String(answers.name ?? "").trim() || name.trim() || chosen.name, answers); }
    catch (caught) { setError(plainError(caught, "It could not be made. Try again.")); setBusy(false); }
  };
  if (chosen) return <section className={styles.panel} aria-labelledby="starter-title">
    <div><Button variant="ghost" size="sm" icon={<ArrowLeft size={16} aria-hidden="true" />} onClick={() => { setChosen(null); setError(""); }}>Back to all</Button></div>
    <div><h2 id="starter-title" ref={heading} tabIndex={-1}>{chosen.name}</h2><p className="ui-muted">{chosen.about}</p></div>
    {chosen.questions.some((question) => question.id === "name") ? null : <div className={styles.form}><FormField label="What is it called?" htmlFor="starter-name"><Input id="starter-name" value={name} maxLength={60} placeholder={chosen.name} onChange={(event) => setName(event.target.value)} /></FormField></div>}
    <QuestionForm key={chosen.id} fresh questions={chosen.questions} submitLabel="Go on" busy={busy} onSubmit={(answers) => void make(answers)} />
    <p className="ui-muted">Next you see what it is and what it may do. Nothing runs until you agree.</p>
    {error ? <Banner tone="danger">{error}</Banner> : null}
  </section>;
  return <ul className={styles.cards}>{starters.map((starter) => <li key={starter.id}><Button variant="secondary" className={styles.choice} icon={starter.kind === "line" ? <Workflow size={20} aria-hidden="true" /> : <AppWindow size={20} aria-hidden="true" />} onClick={() => { setName(""); setChosen(starter); }}><strong>{starter.name}</strong><span>{starter.about}</span></Button></li>)}</ul>;
}
