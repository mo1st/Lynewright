import { useEffect, useState } from "react";
import { appsApi } from "../api/apps";
import { attentionApi } from "../api/attentionClient";
import { DATA_CHANGED } from "./sharedRequest";

/** True for a project without any line and app. While it is not known, nothing moves in the navigation. */
export function useIsNew(projectId: string): boolean {
  const [isNew, setIsNew] = useState(false);
  useEffect(() => {
    setIsNew(false);
    if (!projectId) return undefined;
    let current = true;
    const look = async () => {
      try {
        const [lines, apps] = await Promise.all([attentionApi.lines(projectId), appsApi.list(projectId).then((list) => list.apps.length, () => 0)]);
        if (!current) return;
        setIsNew(!lines.items.length && !apps);
        // Once there is something, the order never goes back during this visit.
        if (lines.items.length || apps) window.removeEventListener(DATA_CHANGED, look);
      } catch { /* The order stays as it is. */ }
    };
    void look();
    window.addEventListener(DATA_CHANGED, look);
    return () => { current = false; window.removeEventListener(DATA_CHANGED, look); };
  }, [projectId]);
  return isNew;
}
