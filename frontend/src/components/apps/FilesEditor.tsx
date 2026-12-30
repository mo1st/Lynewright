import { useCallback, useEffect, useState } from "react";
import { appsApi, type AppDetail, type AppFiles } from "../../api/apps";
import { confirmAction } from "../../context/ConfirmContext";
import { plainError } from "../../lib/plainError";
import { registerNavigationGuard } from "../../router";
import { Banner, Button, FormField, Input, Textarea } from "../ui";
import styles from "./Apps.module.css";

/** The files of an app with a simple editor. Saving makes a new version that waits for a yes. */
export default function FilesEditor({ projectId, app, onSaved }: { projectId: string; app: AppDetail; onSaved: (app: AppDetail) => void }) {
  const [loaded, setLoaded] = useState<AppFiles | null>(null);
  const [changed, setChanged] = useState<Record<string, string | null>>({});
  const [path, setPath] = useState("");
  const [added, setAdded] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const newest = app.versions[0]?.source_sha256;
  const load = useCallback(async () => {
    try { const next = await appsApi.files(projectId, app.id); setLoaded(next); setError(""); setPath((now) => now || Object.keys(next.files)[0] || ""); }
    catch (caught) { setError(plainError(caught, "The files could not be loaded.")); }
  }, [app.id, projectId]);
  useEffect(() => { void load(); }, [load, newest]);
  const dirty = Object.keys(changed).length > 0;
  useEffect(() => {
    if (!dirty) return undefined;
    const unload = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", unload);
    const release = registerNavigationGuard(({ commit }) => { void confirmAction({ title: "Leave without saving?", message: "Your changes to the files are lost.", confirmLabel: "Leave", tone: "danger" }).then((yes) => { if (yes) commit(); }); return false; });
    return () => { window.removeEventListener("beforeunload", unload); release(); };
  }, [dirty]);
  if (!loaded) return error ? <Banner tone="danger">{error}</Banner> : <p role="status">Loading files…</p>;
  const names = [...new Set([...loaded.list.map((item) => item.path), ...Object.keys(changed)])].filter((name) => changed[name] !== null).sort();
  const text = changed[path] ?? loaded.files[path];
  const edit = (value: string) => setChanged((current) => {
    const { [path]: _, ...others } = current;
    return value === loaded.files[path] ? others : { ...others, [path]: value };
  });
  const save = async () => {
    setBusy(true); setError("");
    try { onSaved(await appsApi.writeFiles(projectId, app.id, changed)); setChanged({}); }
    catch (caught) { setError(plainError(caught, "The files could not be saved.")); }
    finally { setBusy(false); }
  };
  const addFile = () => { const name = added.trim(); if (!name) return; if (!names.includes(name)) setChanged((current) => ({ ...current, [name]: "" })); setPath(name); setAdded(""); };
  const remove = async () => {
    if (!await confirmAction({ title: `Remove ${path}?`, message: "It is gone from the next version. Earlier versions keep it.", confirmLabel: "Remove", tone: "danger" })) return;
    setChanged((current) => { const { [path]: _, ...others } = current; return loaded.list.some((item) => item.path === path) ? { ...others, [path]: null } : others; });
    setPath(names.find((name) => name !== path) ?? "");
  };
  return <section className={styles.panel} aria-labelledby="files-title">
    <div><h2 id="files-title">Files</h2><p className="ui-muted">What you save becomes a new version. It is used only after your yes.</p></div>
    <div className={styles.files}>
      <ul className={styles.fileList} aria-label="Files of this app" tabIndex={0}>{names.map((name) => <li key={name}><Button variant={name === path ? "secondary" : "ghost"} size="sm" aria-current={name === path ? "true" : undefined} onClick={() => setPath(name)}>{name}{name in changed ? " (changed)" : ""}</Button></li>)}</ul>
      {text === undefined ? <p>{path ? "This file cannot be shown here: it is too large or not a text." : "Choose a file."}</p>
        : <FormField label={path} htmlFor="file-text"><Textarea id="file-text" className={styles.fileText} rows={20} spellCheck={false} dir="ltr" value={text} onChange={(event) => edit(event.target.value)} /></FormField>}
    </div>
    <form className={styles.actions} onSubmit={(event) => { event.preventDefault(); addFile(); }}><Input aria-label="Name of a new file" value={added} placeholder="pages/about.html" onChange={(event) => setAdded(event.target.value)} /><Button type="submit" variant="secondary" disabled={!added.trim()}>Add file</Button>{path ? <Button variant="ghost" onClick={() => void remove()}>Remove this file</Button> : null}</form>
    {error ? <Banner tone="danger">{error}</Banner> : null}
    <div className={styles.actions}><Button busy={busy} disabled={!dirty} onClick={() => void save()}>Save as a new version</Button>{dirty ? <Button variant="ghost" disabled={busy} onClick={() => setChanged({})}>Undo my changes</Button> : null}</div>
  </section>;
}
