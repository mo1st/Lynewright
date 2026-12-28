/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ status: vi.fn(), attention: vi.fn() }));
vi.mock("./AttentionContext", () => ({ useAttention: mocks.attention }));
vi.mock("../api/healthClient", () => ({ healthApi: { status: mocks.status } }));
const { HealthProvider, useHealth } = await import("./HealthContext");

function Probe() { const { data, error } = useHealth(); return <p>{data ? data.summary : "none"}|{error}</p>; }

describe("HealthProvider", () => {
  it("reads again with the attention data and keeps the last answer when that fails", async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const host = document.createElement("div"); const root = createRoot(host);
    const show = async (data: object | null) => { mocks.attention.mockReturnValue({ data, error: "" }); await act(async () => { root.render(<HealthProvider><Probe /></HealthProvider>); }); };
    mocks.status.mockResolvedValue({ summary: "first", needs_you: [] });
    const attention = {};
    await show(attention); await show(attention);
    expect(mocks.status).toHaveBeenCalledTimes(1); expect(host.textContent).toBe("first|");
    mocks.status.mockRejectedValue(new Error("down"));
    await show({});
    expect(mocks.status).toHaveBeenCalledTimes(2); expect(host.textContent).toBe("first|down");
    act(() => root.unmount());
  });
});
