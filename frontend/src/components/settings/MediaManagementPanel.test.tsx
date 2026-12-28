/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, setActiveProjectId, type ManagedUploadPolicy, type ManagedUploadSession } from "../../api/client";
import { ToastProvider } from "../ui/Feedback";
import { MediaManagementPanel } from "./MediaManagementPanel";

let xhrResults: Array<{ status: number; body: unknown }> = [];
let xhrRequests: MockXHR[] = [];
let holdXhr = false;

class MockXHR {
  upload = { onprogress: null as ((event: ProgressEvent) => void) | null } as unknown as XMLHttpRequestUpload;
  status = 0;
  statusText = "";
  responseText = "";
  method = "";
  url = "";
  sentBody: Document | XMLHttpRequestBodyInit | null = null;
  headers: Record<string, string> = {};
  aborted = false;
  onload: ((event: ProgressEvent) => unknown) | null = null;
  onerror: ((event: ProgressEvent) => unknown) | null = null;
  onabort: ((event: ProgressEvent) => unknown) | null = null;
  constructor() { xhrRequests.push(this); }
  open(method: string, url: string) { this.method = method; this.url = url; }
  setRequestHeader(name: string, value: string) { this.headers[name] = value; }
  send(body: Document | XMLHttpRequestBodyInit | null) {
    this.sentBody = body;
    const result = xhrResults.shift() ?? { status: 200, body: {} };
    const complete = () => {
      if (this.aborted) return;
      if (body instanceof File) this.upload.onprogress?.call(this as unknown as XMLHttpRequest, { lengthComputable: true, loaded: body.size, total: body.size } as ProgressEvent);
      this.status = result.status;
      // The real PUT reply never includes the upload limits, so strip them from every mocked reply.
      const { max_upload_bytes: _limit, allowed_content_types: _types, ...reply } = result.body as Record<string, unknown>;
      this.responseText = JSON.stringify(reply);
      this.onload?.(new ProgressEvent("load"));
    };
    if (!holdXhr) window.setTimeout(complete, 0);
  }
  abort() { this.aborted = true; this.onabort?.(new ProgressEvent("abort")); }
}

const session: ManagedUploadSession = {
  id: "upl_0123456789abcdef0123456789abcdef",
  name: "hello.txt", state: "prepared", size: 5, received: 0, content_type: "text/plain",
  media_id: null, sha256: "", created_at: 1, expires_at: Math.floor(Date.now() / 1000) + 900, transport: "https",
  max_upload_bytes: 100_000_000,
  allowed_content_types: ["application/json", "application/octet-stream", "audio/mp4", "audio/mpeg", "audio/wav", "image/jpeg", "image/png", "image/webp", "text/plain", "video/mp4", "video/webm"],
};
const policy: ManagedUploadPolicy = { max_upload_bytes: session.max_upload_bytes, allowed_content_types: session.allowed_content_types };

let host: HTMLDivElement;
let root: Root | undefined;

function renderPanel() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  root.render(<ToastProvider><MediaManagementPanel /></ToastProvider>);
}

function chooseFile(file: File) {
  const input = host.querySelector<HTMLInputElement>("#media-upload-file")!;
  Object.defineProperty(input, "files", { configurable: true, value: [file] });
  act(() => { input.dispatchEvent(new Event("change", { bubbles: true })); });
}

async function clickButton(label: string) {
  await act(async () => {
    [...host.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent?.includes(label))!.click();
    await new Promise((resolve) => window.setTimeout(resolve, 30));
  });
}

function buttonLabels() {
  return [...host.querySelectorAll<HTMLButtonElement>("button")].map((button) => button.textContent ?? "");
}

describe("MediaManagementPanel", () => {
  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    xhrResults = [];
    xhrRequests = [];
    holdXhr = false;
    vi.stubGlobal("XMLHttpRequest", MockXHR as unknown as typeof XMLHttpRequest);
    setActiveProjectId("project-a");
    vi.spyOn(api, "listManagedMedia").mockResolvedValue({ items: [] });
    vi.spyOn(api, "deleteManagedMedia").mockResolvedValue({ id: "med_x", deleted: true });
    vi.spyOn(api, "beginMediaUpload").mockResolvedValue({
      ...session, put_path: "/api/media/u/first-grant", expires_in_seconds: 900,
    });
    vi.spyOn(api, "grantMediaUpload").mockResolvedValue({
      put_path: "/api/media/u/fresh-grant", expires_in_seconds: 900,
    });
    vi.spyOn(api, "mediaUploadStatus").mockResolvedValue(session);
    vi.spyOn(api, "mediaUploadPolicy").mockResolvedValue(policy);
  });
  afterEach(() => {
    act(() => root?.unmount());
    document.body.innerHTML = "";
    window.history.replaceState(null, "", "/");
    setActiveProjectId("");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    root = undefined;
  });

  it("uploads through XHR, gets a new grant on retry, and displays the media ID and hash", async () => {
    xhrResults.push(
      { status: 410, body: { detail: "Upload grant has expired." } },
      { status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_result", sha256: "a".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(host.textContent).toContain("upload grant expired");
    await clickButton("Retry upload");

    expect(api.beginMediaUpload).toHaveBeenCalledWith("project-a", expect.objectContaining({ size: 5, content_type: "text/plain" }));
    expect(api.grantMediaUpload).toHaveBeenCalledWith("project-a", session.id);
    expect(xhrRequests.map((request) => [request.method, request.url])).toEqual([
      ["PUT", "/api/media/u/first-grant"], ["PUT", "/api/media/u/fresh-grant"],
    ]);
    expect(xhrRequests[0].headers).toEqual({ "Content-Type": "text/plain" });
    expect(xhrRequests[1].headers).toEqual({ "Content-Type": "text/plain" });
    expect(xhrRequests[1].sentBody).toBeInstanceOf(File);
    expect(host.textContent).toContain("med_result");
    expect(host.textContent).toContain("a".repeat(64));
    expect(host.querySelector("progress")?.value).toBe(100);
  });

  it("clears the completed upload and allows another file", async () => {
    xhrResults.push(
      { status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_first", sha256: "a".repeat(64) } },
      { status: 200, body: { ...session, id: "upl_second", name: "again.txt", state: "completed", received: 5, media_id: "med_second", sha256: "b".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["first"], "first.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(host.textContent).toContain("med_first");
    const input = host.querySelector<HTMLInputElement>("#media-upload-file")!;
    expect(input.disabled).toBe(true);
    await clickButton("Upload another file");
    expect(input.disabled).toBe(false);
    expect(input.value).toBe("");
    expect(host.textContent).not.toContain("med_first");
    expect(host.querySelector("progress")).toBeNull();

    chooseFile(new File(["again"], "again.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    expect(api.beginMediaUpload).toHaveBeenCalledTimes(2);
    const firstKey = vi.mocked(api.beginMediaUpload).mock.calls[0][1].idempotency_key;
    const secondKey = vi.mocked(api.beginMediaUpload).mock.calls[1][1].idempotency_key;
    expect(secondKey).not.toBe(firstKey);
    expect(host.textContent).toContain("med_second");
  });

  it("aborts the request and deletes its grant on cancel", async () => {
    holdXhr = true;
    const fetchMock = vi.fn().mockResolvedValue({ status: 204 });
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    expect(host.textContent).toContain("Cancel upload");
    await clickButton("Cancel upload");
    expect(xhrRequests[0].aborted).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith("/api/media/u/first-grant", { method: "DELETE" });
    expect(host.textContent).toContain("Upload cancelled.");
  });

  it("starts a fresh session after a terminal failure so a different file can upload", async () => {
    const secondSession = { ...session, id: "upl_second", name: "second.txt", size: 11 };
    vi.mocked(api.beginMediaUpload)
      .mockResolvedValueOnce({ ...session, put_path: "/api/media/u/first-grant", expires_in_seconds: 900 })
      .mockResolvedValueOnce({ ...secondSession, put_path: "/api/media/u/second-grant", expires_in_seconds: 900 });
    xhrResults.push(
      { status: 415, body: { detail: "Upload content type does not match its bytes." } },
      { status: 200, body: { ...secondSession, state: "completed", received: 11, media_id: "med_recovered", sha256: "c".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(host.textContent).toContain("Choose a file to start a new upload.");
    expect(host.querySelector<HTMLInputElement>("#media-upload-file")?.value).toBe("");
    expect(host.textContent).not.toContain("expected size");
    chooseFile(new File(["hello again"], "second.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.beginMediaUpload).toHaveBeenCalledTimes(2);
    expect(api.grantMediaUpload).not.toHaveBeenCalled();
    expect(host.textContent).toContain("med_recovered");
  });

  it("checks a handoff session after a terminal PUT 409 and asks for a new link", async () => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    xhrResults.push({ status: 409, body: { detail: "Upload SHA-256 does not match its declaration." } });
    vi.mocked(api.mediaUploadStatus).mockResolvedValueOnce(session).mockResolvedValueOnce({ ...session, state: "failed" });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.mediaUploadStatus).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("new upload link");
    expect([...host.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent?.includes("Retry upload"))?.disabled).toBe(true);
  });

  it("keeps a handoff retryable when a grant 409 reports a prepared session", async () => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    vi.mocked(api.grantMediaUpload).mockRejectedValueOnce(new ApiError(409, "An HTTPS upload is already in progress."));
    vi.mocked(api.mediaUploadStatus).mockResolvedValueOnce(session).mockResolvedValueOnce(session);
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.mediaUploadStatus).toHaveBeenCalledTimes(2);
    expect(api.grantMediaUpload).toHaveBeenCalledWith("project-a", session.id);
    expect(host.textContent).toContain("previous upload attempt is still finishing");
    expect([...host.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent?.includes("Retry upload"))?.disabled).toBe(false);
  });

  it.each(["failed", "cancelled", "expired"])("shows the new-link message when loading a %s handoff", async (state) => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    vi.mocked(api.mediaUploadStatus).mockResolvedValue({ ...session, state });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    expect(host.textContent).toContain("new upload link");
    expect(host.querySelector<HTMLInputElement>("#media-upload-file")?.disabled).toBe(true);
  });

  it("shows the new-link message when a handoff grant is refused for an expired session", async () => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    vi.mocked(api.grantMediaUpload).mockRejectedValueOnce(new ApiError(409, "HTTPS upload is not writable."));
    vi.mocked(api.mediaUploadStatus).mockResolvedValueOnce(session).mockResolvedValueOnce({ ...session, state: "expired" });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.mediaUploadStatus).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("new upload link");
    expect(host.querySelector<HTMLInputElement>("#media-upload-file")?.disabled).toBe(true);
  });

  it("shows a completed handoff result even after its session expiry", async () => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    vi.mocked(api.mediaUploadStatus).mockResolvedValue({
      ...session, state: "completed", expires_at: 1, media_id: "med_already_done", sha256: "e".repeat(64),
    });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    expect(host.textContent).toContain("The requested upload is complete.");
    expect(host.textContent).toContain("med_already_done");
    expect(host.textContent).not.toContain("new upload link");
    expect([...host.querySelectorAll<HTMLButtonElement>("button")].some((button) => button.textContent?.includes("Upload another file"))).toBe(false);
  });

  it("keeps a normal session when a grant 409 reports prepared and retries with a fresh grant", async () => {
    xhrResults.push(
      { status: 410, body: { detail: "Upload grant has expired." } },
      { status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_grant_retry", sha256: "f".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    vi.mocked(api.grantMediaUpload).mockRejectedValueOnce(new ApiError(409, "An HTTPS upload is already in progress."));
    await clickButton("Retry upload");

    expect(api.mediaUploadStatus).toHaveBeenCalledWith("project-a", session.id);
    expect(host.textContent).toContain("previous upload attempt is still finishing");
    await clickButton("Retry upload");
    expect(api.grantMediaUpload).toHaveBeenCalledTimes(2);
    expect(api.beginMediaUpload).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("med_grant_retry");
  });

  it("starts a fresh normal upload with a new idempotency key after session expiry", async () => {
    xhrResults.push(
      { status: 410, body: { detail: "Upload grant has expired." } },
      { status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_after_expiry", sha256: "b".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    vi.mocked(api.grantMediaUpload).mockRejectedValueOnce(new ApiError(409, "HTTPS upload is not writable."));
    vi.mocked(api.mediaUploadStatus).mockResolvedValueOnce({ ...session, state: "expired" });
    await clickButton("Retry upload");
    expect(host.textContent).toContain("Choose a file to start a new upload.");

    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    const firstKey = vi.mocked(api.beginMediaUpload).mock.calls[0][1].idempotency_key;
    const secondKey = vi.mocked(api.beginMediaUpload).mock.calls[1][1].idempotency_key;
    expect(api.beginMediaUpload).toHaveBeenCalledTimes(2);
    expect(secondKey).not.toBe(firstKey);
    expect(host.textContent).toContain("med_after_expiry");
  });

  it("keeps a normal session when a PUT 409 reports prepared and allows retry", async () => {
    xhrResults.push(
      { status: 409, body: { detail: "Upload is already in progress." } },
      { status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_put_retry", sha256: "a".repeat(64) } },
    );
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.mediaUploadStatus).toHaveBeenCalledWith("project-a", session.id);
    expect(host.textContent).toContain("previous upload attempt is still finishing");
    await clickButton("Retry upload");
    expect(api.grantMediaUpload).toHaveBeenCalledWith("project-a", session.id);
    expect(api.beginMediaUpload).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("med_put_retry");
  });

  it("discards a normal session after a PUT 409 confirms a terminal state", async () => {
    xhrResults.push({ status: 409, body: { detail: "Upload SHA-256 does not match its declaration." } });
    vi.mocked(api.mediaUploadStatus).mockResolvedValueOnce({ ...session, state: "failed" });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(api.mediaUploadStatus).toHaveBeenCalledWith("project-a", session.id);
    expect(api.beginMediaUpload).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Choose a file to start a new upload.");
    expect([...host.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent?.includes("Retry upload"))?.disabled).toBe(true);
  });

  it("rejects unsupported and oversized files before creating an upload", async () => {
    vi.mocked(api.mediaUploadPolicy).mockResolvedValue({ ...policy, max_upload_bytes: 10, allowed_content_types: ["text/plain"] });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });

    chooseFile(new File(["hello"], "unknown.pdf", { type: "application/pdf" }));
    expect(host.textContent).toContain("Accepted types:");
    expect(host.querySelector<HTMLButtonElement>("button")?.disabled).toBe(true);
    chooseFile(new File(["this is too large"], "large.txt", { type: "text/plain" }));
    expect(host.textContent).toContain("per-file limit of 10 bytes");
    expect(host.querySelector<HTMLButtonElement>("button")?.disabled).toBe(true);
    expect(api.beginMediaUpload).not.toHaveBeenCalled();
    expect(api.grantMediaUpload).not.toHaveBeenCalled();
    expect(xhrRequests).toHaveLength(0);
  });

  it("loads a handoff session, refuses a different size, and uploads through a fresh grant", async () => {
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    xhrResults.push({ status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_handoff", sha256: "b".repeat(64) } });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    expect(host.textContent).toContain("Expected file: hello.txt (1 KB)");

    chooseFile(new File(["no"], "wrong.txt", { type: "text/plain" }));
    expect(host.textContent).toContain("expected size");
    expect(buttonLabels()).not.toContain("Retry upload");
    expect([...host.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent?.includes("Upload file"))?.disabled).toBe(true);

    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    expect(api.mediaUploadStatus).toHaveBeenCalledWith("project-a", session.id);
    expect(api.grantMediaUpload).toHaveBeenCalledWith("project-a", session.id);
    expect(api.beginMediaUpload).not.toHaveBeenCalled();
    expect(host.textContent).toContain("med_handoff");
  });

  it("cancels a handoff transfer without deleting the session and allows retry", async () => {
    holdXhr = true;
    window.history.replaceState(null, "", "/settings/media?upload_id=" + session.id + "&project_id=project-a");
    const fetchMock = vi.fn().mockResolvedValue({ status: 204 });
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    await clickButton("Cancel upload");

    expect(xhrRequests[0].aborted).toBe(true);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(host.textContent).toContain("You can retry this upload.");

    holdXhr = false;
    xhrResults.push({ status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_after_cancel", sha256: "d".repeat(64) } });
    await clickButton("Retry upload");
    expect(api.grantMediaUpload).toHaveBeenCalledTimes(2);
    expect(api.beginMediaUpload).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(host.textContent).toContain("med_after_cancel");
  });

  it("does not show the expected-file line after an ordinary upload completes", async () => {
    xhrResults.push({ status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_plain", sha256: "e".repeat(64) } });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    expect(host.textContent).not.toContain("Expected file:");
    await clickButton("Upload file");

    expect(host.textContent).toContain("med_plain");
    expect(host.textContent).not.toContain("Expected file:");
  });

  it("stops reading Uploading... once the result shows even while the media list reload is pending", async () => {
    xhrResults.push({ status: 200, body: { ...session, state: "completed", received: 5, media_id: "med_pending", sha256: "f".repeat(64) } });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    vi.mocked(api.listManagedMedia).mockImplementation(() => new Promise(() => undefined));
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");

    expect(host.textContent).toContain("med_pending");
    expect(buttonLabels()).not.toContain("Uploading...");
    expect(buttonLabels()).toContain("Upload file");
  });

  it("stores a file of an unknown type as a plain download", async () => {
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "model.blend", { type: "application/x-blender" }));
    expect(host.textContent).not.toContain("Accepted types:");
    await clickButton("Upload file");
    expect(vi.mocked(api.beginMediaUpload).mock.calls[0]?.[1]).toMatchObject({ name: "model.blend", content_type: "application/octet-stream" });
  });

  it("labels the button Upload file, not Retry upload, after an unsupported file is chosen", async () => {
    vi.mocked(api.mediaUploadPolicy).mockResolvedValue({ ...policy, allowed_content_types: ["text/plain"] });
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "unknown.pdf", { type: "application/pdf" }));

    expect(host.textContent).toContain("Accepted types:");
    expect(buttonLabels()).not.toContain("Retry upload");
    expect(buttonLabels()).toContain("Upload file");
    expect(host.querySelector<HTMLButtonElement>("button")?.disabled).toBe(true);
  });

  it("still labels the button Retry upload after a normal upload is cancelled", async () => {
    holdXhr = true;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ status: 204 }));
    await act(async () => { renderPanel(); await new Promise((resolve) => window.setTimeout(resolve, 0)); });
    chooseFile(new File(["hello"], "hello.txt", { type: "text/plain" }));
    await clickButton("Upload file");
    await clickButton("Cancel upload");

    expect(host.textContent).toContain("Upload cancelled.");
    expect(buttonLabels()).toContain("Retry upload");
    expect(buttonLabels()).not.toContain("Uploading...");
  });
});
