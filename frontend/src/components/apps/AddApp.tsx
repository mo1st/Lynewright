import { useEffect, useState } from "react";
import { appsApi } from "../../api/apps";
import { ideasApi, type Starter } from "../../api/ideas";
import { plainError } from "../../lib/plainError";
import { navigate } from "../../router";
import { Banner, Button, FormField, Input, Tabs } from "../ui";
import Starters from "./Starters";
import styles from "./Apps.module.css";

type Way = "starter" | "github" | "idea";
const ADDRESS = /^(https:\/\/)?(www\.)?github\.com\/([\w.-]+)\/([\w.-]+?)(\.git)?(\/.*)?$/i;

/** Three ways to an app. All of them end on its page with the plan and one clear yes. */
export default function AddApp({ projectId }: { projectId: string }) {
  const [way, setWay] = useState<Way>("starter");
  const [starters, setStarters] = useState<Starter[] | null>(null);
  const [startersError, setStartersError] = useState("");
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [ref, setRef] = useState("");
  const [problem, setProblem] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let current = true;
    ideasApi.starters(projectId).then((items) => { if (current) setStarters(items.filter((item) => item.kind === "app")); }).catch((caught) => { if (current) setStartersError(plainError(caught, "The starters could not be loaded.")); });
    return () => { current = false; };
  }, [projectId]);
  const add = async () => {
    const match = ADDRESS.exec(url.trim());
    if (!match) { setProblem("Paste the address of a project on GitHub, for example https://github.com/owner/project."); document.getElementById("app-url")?.focus(); return; }
    setProblem(""); setError(""); setBusy(true);
    try {
      const app = await appsApi.create(projectId, { name: name.trim() || match[4], source: { kind: "github", url: `https://github.com/${match[3]}/${match[4]}`, ...(ref.trim() ? { ref: ref.trim() } : {}) } });
      navigate(`/apps/${encodeURIComponent(app.id)}`);
    } catch (caught) { setError(plainError(caught, "The project could not be added.")); setBusy(false); }
  };
  return <section className={styles.panel} aria-labelledby="add-app-title">
    <div><h2 id="add-app-title">Add an app</h2><p className="ui-muted">Nothing runs before you have seen what it is and said yes.</p></div>
    <Tabs label="Where it comes from" active={way} onChange={setWay} tabs={[{ key: "starter", label: "Ready-made" }, { key: "github", label: "From GitHub" }, { key: "idea", label: "From an idea" }]} />
    {way === "starter" ? startersError ? <Banner tone="danger">{startersError}</Banner> : !starters ? <p role="status">Loading…</p> : starters.length ? <Starters starters={starters} onMake={async (starter, title, answers) => { const app = await appsApi.create(projectId, { name: title, about: starter.about, source: { kind: "starter", id: starter.id, answers } }); navigate(`/apps/${encodeURIComponent(app.id)}`); }} /> : <p>This server has no ready-made apps.</p> : null}
    {way === "github" ? <form className={styles.form} noValidate onSubmit={(event) => { event.preventDefault(); void add(); }}>
      <FormField label="Address of the project" htmlFor="app-url" error={problem ? <span id="app-url-error">{problem}</span> : undefined}><Input id="app-url" type="url" value={url} placeholder="https://github.com/owner/project" aria-invalid={problem ? true : undefined} aria-describedby={problem ? "app-url-error" : undefined} onChange={(event) => setUrl(event.target.value)} /></FormField>
      <FormField label={<>Name <small>(optional)</small></>} htmlFor="app-name"><Input id="app-name" value={name} maxLength={80} onChange={(event) => setName(event.target.value)} /></FormField>
      <details className="ui-disclosure"><summary>Details for experts</summary><FormField label="Branch, tag or commit" htmlFor="app-ref" helpText="Empty: the main branch as it is now. The commit is fixed, later changes do not come in by themselves."><Input id="app-ref" value={ref} onChange={(event) => setRef(event.target.value)} /></FormField></details>
      {error ? <Banner tone="danger">{error}</Banner> : null}
      <div className={styles.actions}><Button type="submit" busy={busy}>Look at it</Button>{busy ? <span role="status" className="ui-muted">Fetching the project. This can take a minute.</span> : null}</div>
    </form> : null}
    {way === "idea" ? <div className={styles.form}><p>Say in your own words what you want to have. You get questions and a proposal.</p><div><Button onClick={() => navigate("/start")}>Start from an idea</Button></div></div> : null}
  </section>;
}
