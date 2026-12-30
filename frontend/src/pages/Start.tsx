import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Circle, ExternalLink, X } from "lucide-react";
import { api } from "../api/client";
import { ideasApi, yesAgain, type Answers, type Idea, type IdeaState, type IdeaSummary, type Starter } from "../api/ideas";
import { openApp } from "../components/apps/openApp";
import QuestionForm from "../components/apps/QuestionForm";
import Starters from "../components/apps/Starters";
import { Badge, Banner, Button, CopyField, type BadgeTone, FormField, PageHeader, PageState, Textarea } from "../components/ui";
import { isConflict, isMissing, plainError } from "../lib/plainError";
import { useLiveRefresh } from "../lib/useLiveRefresh";
import { navigate } from "../router";
import styles from "../components/apps/Apps.module.css";

const EXAMPLES = ["I want customers to book a time, and I want to see the bookings.", "A small website for my bakery with opening hours and photos.", "A quiz about my city that people can play on their phone.", "Tell me every morning which of my web pages are slow.", "A list of my stock that warns me when something runs low."];
const forAssistant = (text: string) => `Use Lynewright for this. I am not a programmer: ask me in plain words and show me no code.\nCall ideas.start with my wish. Ask me the questions that come back, or fill in good answers yourself and tell me which. Show me the proposal: what it does, what it may reach and its limits. Call ideas.accept only after I agreed; I confirm it myself. Then read ideas.get until it is ready and give me the address with apps.open.\n\nMy wish: ${text.trim() || "(write here what you want to have)"}`;
const STATES: Record<IdeaState, [string, BadgeTone]> = { questions: ["Has questions", "warning"], proposal: ["Waits for your yes", "warning"], building: ["Being made", "info"], ready: ["Ready", "success"], failed: ["Did not work", "danger"] };
const ideaPath = (id: string) => `/start?item=${encodeURIComponent(id)}`;

/** From a sentence to something that runs. No step of it needs a technical word. */
export default function Start({ projectId, projectLoading = false, ideaId = "" }: { projectId: string; projectLoading?: boolean; ideaId?: string }) {
  if (!projectId) return <div className={styles.page}><PageHeader title="Start from an idea" description="Say what you want to have. You get it step by step." />{projectLoading ? <PageState kind="loading" message="Loading your project…" /> : <PageState kind="empty" title="No project yet" message="Choose or create a project first." />}</div>;
  return ideaId ? <IdeaPage key={`${projectId}-${ideaId}`} projectId={projectId} ideaId={ideaId} /> : <NewIdea key={projectId} projectId={projectId} />;
}

function NewIdea({ projectId }: { projectId: string }) {
  const [text, setText] = useState("");
  const [ideas, setIdeas] = useState<IdeaSummary[]>([]);
  const [starters, setStarters] = useState<Starter[] | null>(null);
  const [startersError, setStartersError] = useState("");
  const [hasAi, setHasAi] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    let current = true;
    ideasApi.starters(projectId).then((items) => { if (current) setStarters(items); }).catch((caught) => { if (current) { setStarters([]); if (!isMissing(caught)) setStartersError(plainError(caught, "The ready-made ones could not be loaded.")); } });
    ideasApi.list(projectId).then((items) => { if (current) setIdeas(items); }).catch(() => undefined);
    api.getAIReadiness().then(({ tasks }) => { if (current) setHasAi(tasks.some((task) => task.enabled && task.key_configured)); }).catch(() => undefined);
    return () => { current = false; };
  }, [projectId]);
  const send = async () => {
    if (text.trim().length < 3) { setError("Write in one sentence what you want to have."); box.current?.focus(); return; }
    setBusy(true); setError("");
    try { navigate(ideaPath((await ideasApi.create(projectId, { text: text.trim() })).id)); }
    catch (caught) { setError(isMissing(caught) ? "This server cannot turn a sentence into an app yet. Choose a ready-made one below, or ask your assistant." : plainError(caught, "It could not be sent. Your words are still here, try again.")); setBusy(false); }
  };
  return <div className={styles.page}>
    <PageHeader title="Start from an idea" description="Say what you want to have. You get questions, a proposal, and then the finished thing." />
    <form className={styles.panel} onSubmit={(event) => { event.preventDefault(); void send(); }}>
      <FormField label="What do you want to have?" htmlFor="idea-text"><Textarea ref={box} id="idea-text" className={styles.idea} rows={4} maxLength={4000} value={text} placeholder="I want customers to book a time, and I want to see the bookings." onChange={(event) => setText(event.target.value)} /></FormField>
      <ul className={styles.examples} aria-label="Examples">{EXAMPLES.map((example) => <li key={example}><Button variant="secondary" size="sm" className={styles.example} onClick={() => { setText(example); box.current?.focus(); }}>{example}</Button></li>)}</ul>
      {error ? <Banner tone="danger">{error}</Banner> : null}
      <div className={styles.actions}><Button type="submit" busy={busy}>Show me a proposal</Button><span className="ui-muted">{busy ? "Thinking about it. This can take a minute." : "Nothing is made before you agree."}</span></div>
      {hasAi ? null : <Banner title="No AI is connected here">Your sentence then only finds something ready-made that fits. For your own wish, connect an AI under <a href="/settings">Settings</a>, or give your sentence to an assistant.</Banner>}
      <details className="ui-disclosure" open={hasAi ? undefined : true}><summary>Ask an assistant instead</summary><p>Paste this into the chat of an assistant that is connected to Lynewright.</p><CopyField label="Text for your assistant" value={forAssistant(text)} /></details>
    </form>
    {ideas.length ? <section className={styles.panel} aria-labelledby="ideas-title"><h2 id="ideas-title">Go on with an idea</h2>
      <div>{ideas.slice(0, 5).map((item) => <div key={item.id} className={styles.row}><div className={styles.grow}><strong>{item.title}</strong><span className="ui-muted">{item.text}</span></div><Badge tone={STATES[item.state][1]}>{STATES[item.state][0]}</Badge><Button size="sm" variant="secondary" onClick={() => navigate(ideaPath(item.id))}>Show<span className="sr-only"> {item.title}</span></Button></div>)}</div></section> : null}
    <section className={styles.page} aria-labelledby="starters-title"><div><h2 id="starters-title">Or take a ready-made one</h2><p className="ui-muted">Answer a few questions and it is yours. You can change it later.</p></div>
      {startersError ? <Banner tone="danger">{startersError}</Banner> : null}
      {!starters ? <p role="status">Loading…</p> : starters.length ? <Starters starters={starters} onMake={async (starter, _name, answers) => navigate(ideaPath((await ideasApi.create(projectId, { text: starter.name, starter: starter.id, answers })).id))} /> : startersError ? null : <p>This server has no ready-made apps yet.</p>}</section>
  </div>;
}

function IdeaPage({ projectId, ideaId }: { projectId: string; ideaId: string }) {
  const [idea, setIdea] = useState<Idea | null>(null);
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [wish, setWish] = useState("");
  const latest = useRef(0);
  const title = useRef<HTMLHeadingElement>(null);
  const load = useCallback(async () => {
    const mine = ++latest.current;
    try { const next = await ideasApi.get(projectId, ideaId); if (mine === latest.current) { setIdea(next); setLoadError(""); return next; } }
    catch (caught) { if (mine === latest.current) setLoadError(isMissing(caught) ? "This idea is not in this project." : plainError(caught, "The idea could not be loaded.")); }
    return undefined;
  }, [ideaId, projectId]);
  useEffect(() => { void load(); }, [load]);
  useLiveRefresh(load, idea?.state === "building", 3000);
  // Something is set up on another page: the yes becomes possible without a new load of this one.
  useLiveRefresh(load, idea?.state === "proposal" && !idea.can_accept);
  const run = async (what: string, work: () => Promise<Idea>) => {
    setBusy(what); setError("");
    try { const next = await work(); latest.current += 1; setIdea(next); setWish(""); title.current?.focus(); }
    catch (caught) {
      setError(plainError(caught, "That did not work. Try again."));
      // Refused because it is not what the person looked at any more: show how it is now, so that the next yes is for that.
      if (isConflict(caught)) { const now = await load(); if (now && yesAgain(now)) setError(""); title.current?.focus(); }
    }
    finally { setBusy(""); }
  };
  const again = <div><Button variant="ghost" size="sm" onClick={() => navigate("/start")}>Start with another idea</Button></div>;
  if (!idea) return <div className={styles.page}><PageHeader title="Your idea" description="" />{loadError ? <PageState kind="error" message={loadError} actionLabel="Try again" onAction={() => void load()} /> : <PageState kind="loading" message="Loading your idea…" />}{again}</div>;
  const app = idea.makes.find((item) => item.kind === "app" && item.id);
  const line = idea.makes.find((item) => item.kind === "line" && item.id);
  const reason = yesAgain(idea);
  const summary = reason ? idea.summary.slice(1) : idea.summary;
  const heading = reason ? "It needs your yes again" : { questions: "A few questions", proposal: "This is what you would get", building: "It is being made", ready: "It is ready", failed: "It did not work" }[idea.state];
  return <div className={styles.page}>
    <PageHeader title={idea.title || "Your idea"} description={idea.text || "Step by step to something that runs."} />
    <section className={styles.panel} aria-labelledby="idea-step">
      <h2 id="idea-step" ref={title} tabIndex={-1}>{heading}</h2>
      {idea.state === "failed" ? <Banner tone="danger">{idea.error || "It could not be made like this. Say below what should be different, or try a ready-made one."}</Banner> : null}
      {reason ? <Banner tone="warning" title="Please look at it once more">{reason}</Banner> : null}
      {summary.length ? <ul className={styles.sentences}>{summary.map((sentence) => <li key={sentence}>{sentence}</li>)}</ul> : null}
      {idea.state === "proposal" && idea.origin ? <p className="ui-muted">Made from {idea.origin}.</p> : null}
      {idea.needs.length ? <div><h3>What it needs from you</h3><ul className={styles.sentences}>{idea.needs.map((need) => <li key={need.text}>{need.text}{need.where?.startsWith("/") && !need.where.startsWith("//") ? <> <a href={need.where}>Set it here</a></> : null}</li>)}</ul></div> : null}
      {idea.state === "questions" ? <QuestionForm fresh={!idea.checks.length} key={idea.questions.map((question) => question.id).join()} questions={idea.questions} submitLabel="Go on" busy={busy === "answer"} onSubmit={(answers: Answers) => void run("answer", () => ideasApi.answer(projectId, idea.id, answers))} /> : null}
      {idea.state === "building" ? <p role="status">{idea.progress || "This takes a few minutes."} You can leave this page, it goes on.</p> : null}
      {idea.checks.length && ["building", "ready", "failed"].includes(idea.state) ? <ul className={styles.checks} aria-label="Checks">{idea.checks.map((check) => <li key={check.text}>{check.passed ? <Check className={styles.good} size={16} aria-hidden="true" /> : check.passed === false && idea.state !== "building" ? <X className={styles.bad} size={16} aria-hidden="true" /> : <Circle className={styles.waiting} size={16} aria-hidden="true" />}<span>{check.text}<span className="sr-only">{check.passed ? ": works" : check.passed === false && idea.state !== "building" ? ": does not work" : ": not checked yet"}</span></span></li>)}</ul> : null}
      {error ? <Banner tone="danger">{error}</Banner> : null}
      {idea.state === "proposal" ? <div className={styles.actions}><Button busy={busy === "accept"} disabled={Boolean(busy) || !idea.can_accept} onClick={() => void run("accept", () => ideasApi.accept(projectId, idea))}>Yes, make it</Button><span className="ui-muted">{idea.can_accept ? "Not quite right? Say below what to change." : "First do what is listed above."}</span></div> : null}
      {idea.state === "ready" ? <div className={styles.actions}>
        {app ? <Button icon={<ExternalLink size={16} aria-hidden="true" />} busy={busy === "open"} onClick={() => void (async () => { setBusy("open"); setError(""); try { await openApp(projectId, app.id!); } catch (caught) { setError(plainError(caught, "It could not be opened.")); } finally { setBusy(""); } })()}>Open it</Button> : null}
        {app ? <Button variant="secondary" onClick={() => navigate(`/apps/${encodeURIComponent(app.id!)}`)}>Show everything about it</Button> : null}
        {line ? <Button variant={app ? "secondary" : "primary"} onClick={() => navigate(`/lines/${encodeURIComponent(line.id!)}`)}>Show the line</Button> : null}
        {idea.run_id ? <Button variant="secondary" onClick={() => navigate(`/runs/${encodeURIComponent(idea.run_id)}`)}>Show its first run</Button> : null}
      </div> : null}
    </section>
    {["proposal", "ready", "failed"].includes(idea.state) ? <form className={styles.panel} aria-labelledby="change-title" onSubmit={(event) => { event.preventDefault(); if (wish.trim()) void run("change", () => ideasApi.change(projectId, idea.id, wish.trim())); }}>
      <h2 id="change-title">Change it</h2>
      <FormField label="What should be different?" htmlFor="idea-change" helpText="In your own words."><Textarea id="idea-change" rows={3} maxLength={4000} value={wish} placeholder="Also ask for the phone number, and make the page green." onChange={(event) => setWish(event.target.value)} /></FormField>
      <div><Button type="submit" variant="secondary" busy={busy === "change"} disabled={!wish.trim() || Boolean(busy)}>Change it like this</Button></div>
    </form> : null}
    {idea.assistant_text && ["questions", "failed"].includes(idea.state) ? <details className="ui-disclosure"><summary>Ask an assistant instead</summary><p>Paste this into the chat of an assistant that is connected to Lynewright.</p><CopyField label="Text for your assistant" value={idea.assistant_text} /></details> : null}
    {again}
  </div>;
}
