import { useCallback, useEffect, useRef, useState } from "react";
import {
  API_BASE_URL, ApiError, api, describeApiError, getActiveProjectId,
  type ManagedMedia, type ManagedUploadPolicy, type ManagedUploadSession,
} from "../../api/client";
import { Button, Dialog, Table, useToast } from "../ui";
import { SettingsSection as Section } from "./SettingsSection";

function bytes(value: number): string { return value < 1_000_000 ? `${Math.max(1, Math.round(value / 1000))} KB` : `${(value / 1_000_000).toFixed(1)} MB`; }

function uploadErrorMessage(error: unknown): string {
  const message = describeApiError(error, "Upload failed.");
  if (/quota/i.test(message)) return "Storage quota is exhausted. Remove stored media or choose a smaller file.";
  if ((error instanceof ApiError && error.status === 410) || /grant.*expired|expired.*grant/i.test(message)) return "The upload grant expired. Retry to request a fresh grant.";
  if ((error instanceof ApiError && error.status === 413) || (error instanceof ApiError && error.status === 422 && /size/i.test(message))) return "This file is too large for direct upload.";
  if ((error instanceof ApiError && error.status === 415) || /content type/i.test(message)) return "This file type does not match the upload session.";
  return message;
}

const NEEDS_NEW_UPLOAD_LINK = "This upload request can no longer accept a file. Ask the agent for a new upload link.";
const PREVIOUS_UPLOAD_FINISHING = "The previous upload attempt is still finishing. You can retry this upload.";

const ANY_FILE = "application/octet-stream";

/** The type the file is stored under. A type the server does not know is stored as a plain download. */
function uploadType(file: File, policy: ManagedUploadPolicy): string {
  return policy.allowed_content_types.includes(file.type) ? file.type : ANY_FILE;
}

function filePolicyError(file: File, policy: ManagedUploadPolicy): string {
  const contentType = uploadType(file, policy);
  if (!policy.allowed_content_types.includes(contentType)) {
    return `This file type is not supported. Accepted types: ${policy.allowed_content_types.join(", ")}.`;
  }
  if (file.size > policy.max_upload_bytes) {
    return `This file exceeds the per-file limit of ${policy.max_upload_bytes.toLocaleString()} bytes.`;
  }
  return "";
}

function isTerminalUploadFailure(error: unknown, phase: "begin" | "grant" | "put"): boolean {
  if (!(error instanceof ApiError) || phase !== "put") return false;
  if (error.status === 415) return true;
  return error.status === 413 && !/content.?length|does not match.*declaration/i.test(error.message);
}

function putFile(
  path: string,
  file: File,
  contentType: string,
  onProgress: (value: number) => void,
  onRequest: (request: XMLHttpRequest | null) => void,
): Promise<ManagedUploadSession> {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    onRequest(request);
    request.open("PUT", API_BASE_URL + path);
    request.setRequestHeader("Content-Type", contentType);
    request.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(event.total ? Math.round(event.loaded * 100 / event.total) : 0);
    };
    request.onload = () => {
      onRequest(null);
      let response: unknown;
      try { response = JSON.parse(request.responseText); } catch { response = null; }
      const detail = response && typeof response === "object" ? (response as Record<string, unknown>).detail : undefined;
      if (request.status < 200 || request.status >= 300) {
        reject(new ApiError(request.status, typeof detail === "string" ? detail : request.statusText || "Upload failed (" + request.status + ").", detail));
      } else if (response && typeof response === "object") {
        resolve(response as ManagedUploadSession);
      } else {
        reject(new ApiError(request.status, "Upload response was invalid."));
      }
    };
    request.onerror = () => { onRequest(null); reject(new ApiError(0, "Upload network error.")); };
    request.onabort = () => { onRequest(null); reject(new Error("Upload cancelled.")); };
    request.send(file);
  });
}

function idempotencyKey(): string {
  return globalThis.crypto?.randomUUID?.() ?? "upload-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

export function MediaManagementPanel() {
  const { addToast } = useToast();
  const [items, setItems] = useState<ManagedMedia[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [target, setTarget] = useState<ManagedMedia | null>(null);
  const [busy, setBusy] = useState(false);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [handoff, setHandoff] = useState<{ projectId: string; uploadId: string } | null>(null);
  const [uploadProject, setUploadProject] = useState("");
  const [session, setSession] = useState<ManagedUploadSession | null>(null);
  const [uploadPolicy, setUploadPolicy] = useState<ManagedUploadPolicy | null>(null);
  const [handoffLoading, setHandoffLoading] = useState(false);
  const [policyLoading, setPolicyLoading] = useState(false);
  const [handoffUnavailable, setHandoffUnavailable] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [canCancel, setCanCancel] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [uploadError, setUploadError] = useState("");
  const [uploadResult, setUploadResult] = useState<{ media_id: string; sha256: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const requestRef = useRef<XMLHttpRequest | null>(null);
  const putPathRef = useRef("");
  const cancelledRef = useRef(false);
  const reload = useCallback(async () => {
    setLoading(true); setError("");
    try { setItems((await api.listManagedMedia()).items); }
    catch (caught) { setError(describeApiError(caught, "Managed media could not be loaded.")); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const uploadId = params.get("upload_id");
    const projectId = params.get("project_id");
    if (!uploadId && !projectId) {
      let active = true;
      setPolicyLoading(true);
      api.mediaUploadPolicy().then((value) => { if (active) setUploadPolicy(value); }).catch((caught) => {
        if (active) setUploadError(describeApiError(caught, "Upload limits could not be loaded."));
      }).finally(() => { if (active) setPolicyLoading(false); });
      return () => { active = false; };
    }
    if (!uploadId || !projectId) { setUploadError("The upload handoff requires both a project and an upload."); return; }
    let active = true;
    setHandoff({ projectId, uploadId });
    setUploadProject(projectId);
    setHandoffLoading(true);
    api.mediaUploadStatus(projectId, uploadId).then((value) => {
      if (!active) return;
      setSession(value);
      setUploadPolicy(value);
      if (value.state === "completed" && value.media_id && value.sha256) {
        setUploadResult({ media_id: value.media_id, sha256: value.sha256 });
      } else if (["failed", "cancelled", "expired"].includes(value.state) || value.expires_at <= Date.now() / 1000) {
        setHandoffUnavailable(true);
        setUploadError(NEEDS_NEW_UPLOAD_LINK);
      }
    }).catch((caught) => {
      if (active) setUploadError(describeApiError(caught, "The upload session could not be loaded."));
    }).finally(() => { if (active) setHandoffLoading(false); });
    return () => { active = false; };
  }, []);
  async function remove() {
    if (!target) return;
    setBusy(true); setError("");
    try { await api.deleteManagedMedia(target.id); setTarget(null); await reload(); addToast({ tone: "success", message: "Media removed." }); }
    catch (caught) { setError(describeApiError(caught, "Media could not be removed.")); }
    finally { setBusy(false); }
  }
  async function upload() {
    if (!selectedFile || uploading || handoffLoading || handoffUnavailable || (handoff && !session)) return;
    const policy = session ?? uploadPolicy;
    if (!policy) { setUploadError("Upload limits are still loading."); return; }
    const validationError = filePolicyError(selectedFile, policy);
    if (validationError) { setUploadError(validationError); return; }
    if (session && selectedFile.size !== session.size) {
      setUploadError("Choose a file with the expected size of " + bytes(session.size) + ".");
      return;
    }
    const projectId = handoff?.projectId ?? (uploadProject || getActiveProjectId());
    if (!projectId) { setUploadError("Select a project before uploading."); return; }
    cancelledRef.current = false;
    setUploading(true); setCanCancel(false); setProgress(0); setUploadError(""); setUploadResult(null);
    let phase: "begin" | "grant" | "put" = "begin";
    let uploadId = session?.id;
    try {
      let putPath: string;
      let contentType = session?.content_type;
      if (uploadId) {
        phase = "grant";
        putPath = (await api.grantMediaUpload(projectId, uploadId)).put_path;
      } else {
        const started = await api.beginMediaUpload(projectId, {
          name: selectedFile.name,
          size: selectedFile.size,
          content_type: uploadType(selectedFile, policy),
          idempotency_key: idempotencyKey(),
        });
        setUploadProject(projectId);
        setSession(started);
        uploadId = started.id;
        putPath = started.put_path;
        contentType = started.content_type;
      }
      phase = "put";
      putPathRef.current = putPath;
      const result = await putFile(putPath, selectedFile, contentType ?? "application/octet-stream", setProgress, (request) => {
        requestRef.current = request;
        setCanCancel(Boolean(request));
      });
      // The PUT reply carries the session only; keep the upload limits the panel validates against.
      setSession({ ...result, max_upload_bytes: policy.max_upload_bytes, allowed_content_types: policy.allowed_content_types });
      if (result.media_id && result.sha256) setUploadResult({ media_id: result.media_id, sha256: result.sha256 });
      setProgress(100);
      setUploading(false);
      await reload();
    } catch (caught) {
      if (!cancelledRef.current && caught instanceof ApiError && caught.status === 409 && uploadId && (phase === "grant" || phase === "put")) {
        let current: ManagedUploadSession | null = null;
        try {
          current = await api.mediaUploadStatus(projectId, uploadId);
          setSession(current);
        } catch {
          current = null;
        }
        if (!current) setUploadError(uploadErrorMessage(caught));
        else if (current.state === "completed" && current.media_id && current.sha256) {
          setUploadResult({ media_id: current.media_id, sha256: current.sha256 });
          setProgress(100);
        } else if (["failed", "cancelled", "expired"].includes(current.state) || current.expires_at <= Date.now() / 1000) {
          if (handoff) {
            setHandoffUnavailable(true);
            setUploadError(NEEDS_NEW_UPLOAD_LINK);
          } else {
            setSession(null);
            setUploadProject("");
            setSelectedFile(null);
            setProgress(null);
            if (fileInputRef.current) fileInputRef.current.value = "";
            setUploadError(uploadErrorMessage(caught) + " Choose a file to start a new upload.");
          }
        } else if (current.state === "prepared") setUploadError(PREVIOUS_UPLOAD_FINISHING);
        else setUploadError(uploadErrorMessage(caught));
      } else if (!cancelledRef.current && isTerminalUploadFailure(caught, phase)) {
        if (handoff) {
          setHandoffUnavailable(true);
          setUploadError(NEEDS_NEW_UPLOAD_LINK);
        } else {
          setSession(null);
          setUploadProject("");
          setSelectedFile(null);
          setProgress(null);
          if (fileInputRef.current) fileInputRef.current.value = "";
          setUploadError(uploadErrorMessage(caught) + " Choose a file to start a new upload.");
        }
      } else if (!cancelledRef.current) setUploadError(uploadErrorMessage(caught));
    } finally {
      requestRef.current = null;
      putPathRef.current = "";
      setCanCancel(false);
      setUploading(false);
    }
  }
  function cancelUpload() {
    const request = requestRef.current;
    if (!request) return;
    cancelledRef.current = true;
    const putPath = putPathRef.current;
    request.abort();
    if (!handoff) {
      if (putPath) void fetch(API_BASE_URL + putPath, { method: "DELETE" }).catch(() => undefined);
      setSession(null);
      setUploadProject("");
    }
    setUploadError(handoff ? "Upload cancelled. You can retry this upload." : "Upload cancelled.");
    setProgress(null);
    setCanCancel(false);
  }
  function uploadAnotherFile() {
    setSelectedFile(null);
    setSession(null);
    setUploadResult(null);
    setProgress(null);
    setUploadError("");
    setUploadProject("");
    if (fileInputRef.current) fileInputRef.current.value = "";
  }
  const activePolicy = session ?? uploadPolicy;
  const validationError = selectedFile && activePolicy ? filePolicyError(selectedFile, activePolicy) : "";
  const sizeMismatch = Boolean(selectedFile && session && selectedFile.size !== session.size);
  const uploadProjectId = handoff?.projectId ?? (uploadProject || getActiveProjectId());
  return <div className="page-stack">
    <Section title="Managed media" description="Remove generated images and files stored by integrations. This does not remove line run history.">
      <div className="form-grid" aria-label="Upload media">
        <h3>Upload media</h3>
        {handoffLoading ? <p role="status" className="muted-text">Loading the requested upload...</p> : null}
        {policyLoading ? <p role="status" className="muted-text">Loading upload limits...</p> : null}
        {handoff && session ? <p role="status" className="muted-text">Expected file: <strong>{session.name}</strong> ({bytes(session.size)})</p> : null}
        <label htmlFor="media-upload-file">Choose a file</label>
        <input ref={fileInputRef} id="media-upload-file" type="file" disabled={handoffLoading || handoffUnavailable || Boolean(uploadResult)} onChange={(event) => {
          const file = event.target.files?.[0] ?? null;
          setSelectedFile(file); setUploadError(""); setUploadResult(null);
          if (file) {
            const policy = session ?? uploadPolicy;
            const policyError = policy ? filePolicyError(file, policy) : "";
            if (policyError) setUploadError(policyError);
            else if (session && file.size !== session.size) setUploadError("Choose a file with the expected size of " + bytes(session.size) + ".");
          }
        }} />
        {selectedFile ? <p className="muted-text">Selected: {selectedFile.name} ({bytes(selectedFile.size)})</p> : null}
        {uploadError || validationError ? <p role="alert" className="form-error">{uploadError || validationError}</p> : null}
        {progress !== null ? <progress max={100} value={progress} aria-label="Upload progress" /> : null}
        <div className="button-row">
          <Button variant="primary" disabled={!selectedFile || !activePolicy || uploading || handoffLoading || policyLoading || handoffUnavailable || sizeMismatch || Boolean(validationError) || Boolean(uploadResult) || (Boolean(handoff) && !session)} onClick={() => void upload()}>
            {uploading ? "Uploading..." : uploadError && !validationError && !sizeMismatch ? "Retry upload" : "Upload file"}
          </Button>
          {canCancel ? <Button variant="secondary" onClick={cancelUpload}>Cancel upload</Button> : null}
        </div>
        {uploadResult ? <div role="status"><p>{handoff ? "The requested upload is complete." : "Upload complete."}</p><p>Media ID: <code>{uploadResult.media_id}</code></p><p>SHA-256: <code>{uploadResult.sha256}</code></p></div> : null}
        {uploadResult && !handoff ? <Button variant="secondary" onClick={uploadAnotherFile}>Upload another file</Button> : null}
        {!handoff && !session && selectedFile && !uploadProjectId ? <p className="muted-text">Select a project before uploading.</p> : null}
      </div>
      {error && !target ? <p role="alert" className="form-error">{error}</p> : null}
      <Table label="Managed media" rows={items} loading={loading} empty="No managed media stored." getRowKey={(item) => item.id} columns={[
        { key: "name", header: "File", render: (item) => <strong>{item.name}</strong> },
        { key: "type", header: "Type", render: (item) => item.content_type },
        { key: "size", header: "Size", render: (item) => bytes(item.bytes) },
        { key: "owner", header: "Integration", render: (item) => item.integration_id || "—" },
      ]} rowActions={(item) => <Button variant="danger" size="sm" onClick={() => setTarget(item)}>Remove</Button>} />
    </Section>
    <Dialog open={Boolean(target)} title={`Remove ${target?.name ?? "media"}?`} description="The stored file and its media links will be removed. Run history remains." onClose={() => setTarget(null)}>
      {target ? <div className="page-stack">{error ? <p role="alert" className="form-error">{error}</p> : null}<p>{target.content_type} · {bytes(target.bytes)}</p><footer className="dialog-actions"><Button variant="danger" busy={busy} onClick={() => void remove()}>Remove media</Button><Button variant="secondary" onClick={() => setTarget(null)}>Cancel</Button></footer></div> : null}
    </Dialog>
  </div>;
}
