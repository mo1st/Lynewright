import { expect, test } from "@playwright/test";

test("uploads a small file from the media settings page", async ({ page }) => {
  const user = {
    id: 17, email: "admin@example.test", role: "admin", is_active: true,
    active_tenant_id: "tenant-a",
    tenants: [{ id: "tenant-a", slug: "tenant-a", name: "Tenant A", role: "admin", default_project_id: "project-a" }],
  };
  const upload = {
    id: "upl_0123456789abcdef0123456789abcdef", name: "hello.txt", state: "prepared",
    size: 5, received: 0, sha256: "", content_type: "text/plain", media_id: null,
    created_at: 1, expires_at: 9999999999, transport: "https",
    max_upload_bytes: 100_000_000,
    allowed_content_types: ["application/json", "application/octet-stream", "audio/mpeg", "audio/mp4", "audio/wav", "image/png", "text/plain", "video/mp4", "video/webm"],
  };
  // The real PUT reply carries the session only, without the upload limits.
  const { max_upload_bytes: _limit, allowed_content_types: _types, ...uploadSession } = upload;
  const finished = { ...uploadSession, state: "completed", received: 5, media_id: "med_browser", sha256: "a".repeat(64) };
  const pageErrors: string[] = [];
  let beginCount = 0;
  page.on("pageerror", (error) => pageErrors.push(error.message));

  await page.addInitScript(() => {
    localStorage.setItem("lynewright.session-token", "test-dashboard-session");
    localStorage.setItem("lynewright.active-tenant", "tenant-a");
  });
  await page.route((url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/api/auth/me") return route.fulfill({ json: user });
    if (path === "/api/tenants/tenant-a/projects") return route.fulfill({ json: [{ project_id: "project-a", tenant_id: "tenant-a", name: "Project A" }] });
    if (path === "/api/media" && request.method() === "GET") return route.fulfill({ json: { items: [] } });
    if (path === "/api/media/uploads/policy") return route.fulfill({ json: {
      max_upload_bytes: 100_000_000,
      allowed_content_types: ["application/json", "application/octet-stream", "audio/mpeg", "audio/mp4", "audio/wav", "image/png", "text/plain", "video/mp4", "video/webm"],
    } });
    if (path.startsWith("/api/projects/project-a/media/uploads") && request.method() === "POST") {
      const body = request.postDataJSON();
      beginCount += 1;
      const id = beginCount === 1 ? upload.id : "upl_1123456789abcdef0123456789abcdef";
      return route.fulfill({ json: { ...upload, id, name: body.name, size: body.size, put_path: `/api/media/u/browser-grant-${beginCount}`, expires_in_seconds: 900 } });
    }
    if (path.startsWith("/api/media/u/browser-grant-") && request.method() === "PUT") {
      expect(request.headers().authorization).toBeUndefined();
      expect(request.headers()["x-lynewright-tenant-id"]).toBeUndefined();
      expect(request.headers()["x-lynewright-project-id"]).toBeUndefined();
      expect(request.headers()["content-type"]).toBe("text/plain");
      if (path.endsWith("-1")) {
        expect(request.postDataBuffer()).toEqual(Buffer.from("bad"));
        return route.fulfill({ status: 415, json: { detail: "Upload content type does not match its bytes." } });
      }
      expect(request.postDataBuffer()).toEqual(Buffer.from("hello"));
      return route.fulfill({ json: finished });
    }
    if (path.startsWith("/api/production-lines")) return route.fulfill({ json: { items: [] } });
    if (path === "/api/catalogue") return route.fulfill({ json: { items: [], status: { dev_key_trusted: false }, install_policy: "closed" } });
    if (path.includes("/operator/approvals")) return route.fulfill({ json: [] });
    if (path.includes("/integration-management")) return route.fulfill({ json: { items: [] } });
    return route.fulfill({ json: {} });
  });

  await page.goto("/settings/media");
  await expect(page.getByRole("heading", { name: "Upload media" })).toBeVisible();
  await page.getByLabel("Choose a file").setInputFiles({
    name: "bad.txt", mimeType: "text/plain", buffer: Buffer.from("bad"),
  });
  await page.getByRole("button", { name: "Upload file" }).click();
  await expect(page.getByRole("alert")).toContainText("type does not match");

  await page.getByLabel("Choose a file").setInputFiles({
    name: "hello.txt", mimeType: "text/plain", buffer: Buffer.from("hello"),
  });
  await page.getByRole("button", { name: "Upload file" }).click();

  await expect(page.getByText("med_browser")).toBeVisible();
  await expect(page.getByText("a".repeat(64))).toBeVisible();
  expect(beginCount).toBe(2);
  expect(pageErrors).toEqual([]);
});
