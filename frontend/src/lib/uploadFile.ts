// One way to send a file to Lynewright, for the media page, the forms of a step and "Start run".
import { api, API_BASE_URL, ApiError, type ManagedUploadPolicy, type ManagedUploadSession } from "../api/client";

export const ANY_FILE = "application/octet-stream";

/** The type the file is stored under. A type the server does not know is stored as a plain download. */
export function uploadType(file: File, policy: ManagedUploadPolicy): string {
  return policy.allowed_content_types.includes(file.type) ? file.type : ANY_FILE;
}

export function uploadKey(): string {
  return globalThis.crypto?.randomUUID?.() ?? "upload-" + Date.now() + "-" + Math.random().toString(16).slice(2);
}

export function putFile(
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

/** Stores a file of this project and gives its id. */
export async function uploadFile(projectId: string, file: File, onProgress: (value: number) => void = () => undefined): Promise<string> {
  const policy = await api.mediaUploadPolicy();
  if (file.size > policy.max_upload_bytes) throw new Error(`This file is larger than ${policy.max_upload_bytes.toLocaleString()} bytes.`);
  const type = uploadType(file, policy);
  const session = await api.beginMediaUpload(projectId, { name: file.name, size: file.size, content_type: type, idempotency_key: uploadKey() });
  const done = await putFile(session.put_path, file, type, onProgress, () => undefined);
  const id = done.media_id || (await api.mediaUploadStatus(projectId, session.id)).media_id;
  if (!id) throw new Error("The file arrived but was not stored. Try it again.");
  return id;
}
