// Take a file that is stored here already, or send one from this computer. The value is the id of the file.
import { useEffect, useId, useRef, useState } from "react";
import { Upload } from "lucide-react";
import { api, type ManagedMedia } from "../../api/client";
import { useProject } from "../../context/ProjectContext";
import { uploadFile } from "../../lib/uploadFile";
import { relativeTime } from "../../lib/time";
import { Button } from "../ui/Button";
import { Select } from "../ui/FormControls";
import styles from "./FileChooser.module.css";

/** Two files may have the same name, so each one says when it came. The server writes the time without a zone, in UTC. */
function storedAt(file: ManagedMedia): string {
  const time = Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(file.created_at) ? file.created_at : `${file.created_at.replace(" ", "T")}Z`);
  return Number.isNaN(time) ? "" : ` (${relativeTime(time / 1000)})`;
}

export function FileChooser({ id, label, value, projectId, required = false, onChange }: { id?: string; label: string; value: string; projectId?: string; required?: boolean; onChange: (value: string) => void }) {
  const project = useProject();
  const own = useId();
  const picker = useRef<HTMLInputElement>(null);
  const [files, setFiles] = useState<ManagedMedia[] | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState("");
  const target = projectId || project.projectId;
  const load = async () => {
    try { setFiles((await api.listManagedMedia()).items.filter((file) => !target || !file.project_id || file.project_id === target)); }
    catch (caught) { setFiles([]); setError(caught instanceof Error ? caught.message : "The stored files could not be loaded."); }
  };
  useEffect(() => { void load(); }, [target]);
  const send = async (file: File | undefined) => {
    if (!file || !target) return;
    setError(""); setProgress(0);
    try { const stored = await uploadFile(target, file, setProgress); await load(); onChange(stored); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The file could not be stored."); }
    finally { setProgress(null); if (picker.current) picker.current.value = ""; }
  };
  return <div className={styles.chooser}>
    <Select id={id ?? own} aria-label={label} value={value} required={required} disabled={progress !== null} onChange={(event) => onChange(event.target.value)}>
      <option value="">{files === null ? "Loading files…" : files.length ? "Choose a file…" : "No file is stored yet"}</option>
      {value && !files?.some((file) => file.id === value) ? <option value={value}>{files === null ? "Your file" : "A file that is not in this list"}</option> : null}
      {files?.map((file) => <option key={file.id} value={file.id}>{file.name}{storedAt(file)}</option>)}
    </Select>
    <input ref={picker} type="file" hidden aria-label={`File for ${label}`} onChange={(event) => void send(event.target.files?.[0])} />
    <Button type="button" variant="secondary" size="sm" busy={progress !== null} icon={<Upload size={14} aria-hidden="true" />} onClick={() => picker.current?.click()}>{progress === null ? "Upload a file" : `Uploading ${progress}%`}<span className="sr-only"> for {label}</span></Button>
    {error ? <small className={styles.error} role="alert">{error}</small> : null}
  </div>;
}
