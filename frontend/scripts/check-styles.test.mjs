import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

const script = fileURLToPath(new URL("./check-styles.mjs", import.meta.url));

function check(css, { file = "components/example.module.css", tokens = ":root { --color-text: #fff; }", screens = {} } = {}) {
  const temporaryRoot = fs.realpathSync(os.tmpdir());
  const temporary = fs.mkdtempSync(path.join(temporaryRoot, "lynewright-style-check-"));
  try {
    for (const [relative, content] of [["styles/tokens.css", tokens], [file, css], ...Object.entries(screens)]) {
      const target = path.join(temporary, "src", relative);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, content);
    }
    const result = spawnSync(process.execPath, [script], { cwd: temporary, encoding: "utf8" });
    assert.ifError(result.error);
    return { status: result.status, output: result.stdout + result.stderr };
  } finally {
    assert.equal(path.dirname(fs.realpathSync(temporary)), temporaryRoot);
    fs.rmSync(temporary, { recursive: true, force: true });
  }
}

test("accepts token colours, variables, and comments", () => {
  assert.equal(check("/* #fff !important */ .example { color: var(--color-text); }").status, 0);
});

for (const color of ["#abc", "#11223344", "rgb(1, 2, 3)", "hsl(0 0% 0%)"]) {
  test(`rejects ${color} outside tokens`, () => {
    const result = check(`.example { color: ${color}; }`);
    assert.equal(result.status, 1);
    assert.match(result.output, /color literal outside tokens/);
  });
}

for (const important of ["!important", "! IMPORTANT", "! /* comment */ important"]) {
  test(`rejects declaration priority ${important}`, () => {
    const result = check(`.example { color: var(--color-text) ${important}; }`);
    assert.equal(result.status, 1);
    assert.match(result.output, /!important declaration/);
  });
}

test("rejects important declarations in tokens", () => {
  const result = check(".example { color: var(--color-text); }", { tokens: ":root { --color-text: #fff !important; }" });
  assert.equal(result.status, 1);
});

test("rejects malformed CSS", () => {
  const result = check(".example { color: var(--color-text);");
  assert.equal(result.status, 1);
  assert.match(result.output, /Unclosed block/);
});

test("rejects CSS outside the allowed locations", () => {
  const result = check(".example { color: var(--color-text); }", { file: "other.css" });
  assert.equal(result.status, 1);
  assert.match(result.output, /CSS file must be/);
});

test("rejects a class name that no stylesheet defines", () => {
  const result = check(".known { color: var(--color-text); }", { screens: { "pages/Example.tsx": 'export const Example = () => <div className="known mystery-grid" />;' } });
  assert.equal(result.status, 1);
  assert.match(result.output, /class "mystery-grid" has no style rule/);
  assert.doesNotMatch(result.output, /class "known"/);
});

test("accepts defined class names, module classes and run-time hooks", () => {
  const screen = 'export const Example = ({ styles, on }) => <div className={`${styles.card} known ${on ? "is-on" : ""}`}><button className="ui-button known" /></div>;';
  assert.equal(check(".known { color: var(--color-text); }", { screens: { "pages/Example.tsx": screen } }).status, 0);
});

test("rejects inline styles in screens but allows computed chart values", () => {
  const inline = 'export const Example = () => <div style={{ marginTop: 14 }} />;';
  const result = check(".known { color: var(--color-text); }", { screens: { "pages/Example.tsx": inline } });
  assert.equal(result.status, 1);
  assert.match(result.output, /inline style/);
  assert.equal(check(".known { color: var(--color-text); }", { screens: { "components/charts/Bar.tsx": inline } }).status, 0);
});
