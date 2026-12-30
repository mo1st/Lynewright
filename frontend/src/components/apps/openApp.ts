import { appsApi } from "../../api/apps";

/** The address works once and only for a short time, so it is asked for at the click. The window opens first: browsers block it later. */
export async function openApp(projectId: string, appId: string): Promise<void> {
  const page = window.open("", "_blank");
  try {
    const { url } = await appsApi.open(projectId, appId);
    if (!/^https?:\/\//i.test(url)) throw new Error("The server sent an address that cannot be opened.");
    if (!page) throw new Error("Your browser blocked the new window. Allow windows for this page and try again.");
    page.opener = null;
    page.location.replace(url);
  } catch (error) { page?.close(); throw error; }
}
