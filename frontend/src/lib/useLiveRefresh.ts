import { useEffect, useRef } from "react";

/** Load again every few seconds, only while something moves and the page is in view. */
export function useLiveRefresh(load: () => unknown, moving: boolean, everyMs = 5000): void {
  const latest = useRef(load);
  useEffect(() => { latest.current = load; });
  useEffect(() => {
    if (!moving) return undefined;
    let timer = 0;
    const update = () => { if (timer) window.clearInterval(timer); timer = 0; if (!document.hidden) timer = window.setInterval(() => void latest.current(), everyMs); };
    update();
    document.addEventListener("visibilitychange", update);
    return () => { document.removeEventListener("visibilitychange", update); if (timer) window.clearInterval(timer); };
  }, [everyMs, moving]);
}
