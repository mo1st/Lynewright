import { describe, expect, it } from "vitest";
import { ADMIN_SETTINGS_NAV, orderedNav, PRIMARY_NAV, SETTINGS_NAV } from "./navigation";

describe("dashboard navigation", () => {
  it("has the Lynewright areas in order", () => {
    expect(PRIMARY_NAV.map((item) => item.label)).toEqual(["Start", "Overview", "Lines", "Apps", "Runs", "Reviews", "Integrations", "Catalogue", "Settings"]);
  });
  it("puts Start first only while there is nothing yet, and never leaves it out", () => {
    expect(orderedNav(PRIMARY_NAV, true)[0].page).toBe("start");
    expect(orderedNav(PRIMARY_NAV, false).map((item) => item.label)).toEqual(["Overview", "Lines", "Apps", "Runs", "Reviews", "Integrations", "Catalogue", "Start", "Settings"]);
  });
  it("keeps Operator and Application Logs inside Settings", () => {
    expect(SETTINGS_NAV.map((item) => [item.path, item.label])).toEqual([
      ["/settings", "AI providers"],
      ["/settings/operator", "Operator"],
      ["/settings/telegram", "Telegram"],
      ["/settings/logs", "Application logs"],
    ]);
  });
  it("adds Users as an admin-only Settings tab", () => {
    expect(ADMIN_SETTINGS_NAV).toEqual({ page: "users", path: "/settings/users", label: "Users" });
  });
});
