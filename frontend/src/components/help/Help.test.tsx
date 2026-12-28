import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Markdown } from "./Markdown";
import { HelpLink } from "./HelpLink";

describe("help text", () => {
  it("renders headings, lists, bold, code and topic links", () => {
    const html = renderToStaticMarkup(<Markdown source={"## Do this\n\n1. Open **Runs** and `retry`.\n   - [More](help:run-failed)\n2. Wait\n   a bit.\n\nDone."} />);
    expect(html).toBe('<h2>Do this</h2><ol><li>Open <strong>Runs</strong> and <code>retry</code>.<ul><li><a href="/help?topic=run-failed">More</a></li></ul></li><li>Wait a bit.</li></ol><p>Done.</p>');
  });
  it("never turns a topic file into HTML or an outside link", () => {
    const html = renderToStaticMarkup(<Markdown source={"<img src=x onerror=alert(1)> [bad](javascript:alert) [out](https://example.test)"} />);
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<a");
    expect(html).toContain("bad");
  });
  it("links a page to its topic", () => {
    expect(renderToStaticMarkup(<HelpLink page="reviews" />)).toContain('href="/help?topic=approvals"');
    expect(renderToStaticMarkup(<HelpLink page="account" />)).toBe("");
  });
});
