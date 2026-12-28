import fs from "node:fs";
import path from "node:path";
import postcss from "postcss";

/**
 * Static guards for the design language (docs/design-system.md).
 *   1. CSS lives in the token/base/element/pattern files or in a component/page CSS Module.
 *   2. Colours are written in tokens.css and nowhere else; no !important.
 *   3. Every class name a screen uses is defined by some stylesheet. A name with
 *      no rule falls back to raw browser layout — the cause of overlapping screens.
 *   4. Screens do not style inline. Only computed values (a chart bar's width) may,
 *      in the files listed below.
 */
const root = path.resolve("src");
const globalSheets = new Set(["styles/tokens.css", "styles/base.css", "styles/elements.css", "styles/patterns.css"]);
// Inline style is allowed here because the value is computed from data at run time.
const inlineStyleAllowed = [/^components\/charts\//, /^components\/ui\/ClampedText\.tsx$/];
// Names that are hooks for tests or scripts, or prefixes completed at run time; they carry no style on purpose.
const classHooks = [/^ui-(?:button|icon-button|nav-item|input|select|textarea|choice|account-trigger|theme-option|theme-toggle|overview-link|wide)$/, /^(?:level|integration-status-)-?$/, /^is-/, /^(?:ui-page-state--empty|text-clamp--expandable|design-active-nav)$/];

function walk(dir, test) {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(dir, entry.name);
    return entry.isDirectory() ? walk(file, test) : test(file) ? [file] : [];
  });
}
const relative = (file) => path.relative(root, file).replaceAll("\\", "/");
const commentsRemoved = (value) => value.replace(/\/\*[\s\S]*?\*\//g, "");
const files = walk(root, (file) => file.endsWith(".css"));
const failures = [];
const defined = new Set();
for (const file of files) {
  const rel = relative(file);
  if (!globalSheets.has(rel) && !/^(?:components|pages)\/.+\.module\.css$/.test(rel)) failures.push(`${rel}: CSS file must be a token/base/element/pattern file or a component/page CSS Module`);
  const source = commentsRemoved(fs.readFileSync(file, "utf8"));
  let stylesheet;
  try {
    stylesheet = postcss.parse(source, { from: file });
  } catch (error) {
    failures.push(`${rel}: ${error.reason ?? error.message}`);
    continue;
  }
  if (rel !== "styles/tokens.css" && /#[0-9a-f]{3,8}\b|\b(?:rgb|rgba|hsl|hsla)\s*\(/i.test(source)) failures.push(`${rel}: color literal outside tokens.css`);
  stylesheet.walkDecls((declaration) => {
    if (declaration.important) failures.push(`${rel}: !important declaration is not on the allowlist`);
  });
  stylesheet.walkRules((rule) => {
    for (const match of rule.selector.matchAll(/\.(-?[_a-zA-Z][\w-]*)/g)) defined.add(match[1]);
  });
}

const screens = walk(root, (file) => file.endsWith(".tsx") && !/\.test\.tsx$/.test(file));
const undefinedNames = new Map();
for (const file of screens) {
  const rel = relative(file);
  const source = fs.readFileSync(file, "utf8");
  if (/\bstyle=\{\{/.test(source) && !inlineStyleAllowed.some((pattern) => pattern.test(rel))) {
    failures.push(`${rel}: inline style — use a pattern from components/ui (Stack, Cluster, FieldGrid…) or a CSS Module class`);
  }
  for (const match of source.matchAll(/className=(?:"([^"]*)"|\{`([^`]*)`\})/g)) {
    const literal = (match[1] ?? match[2]).replace(/\$\{[^}]*\}/g, " ");
    for (const name of literal.split(/\s+/)) {
      if (!/^[a-z][\w-]*$/i.test(name) || defined.has(name) || classHooks.some((pattern) => pattern.test(name))) continue;
      if (!undefinedNames.has(name)) undefinedNames.set(name, rel);
    }
  }
}
for (const [name, rel] of undefinedNames) failures.push(`${rel}: class "${name}" has no style rule — add it to the pattern it is in styles/patterns.css, or use a component from components/ui`);

if (failures.length) { console.error(failures.join("\n")); process.exitCode = 1; }
else console.log(`Style guards passed: ${files.length} stylesheets, ${screens.length} screens, 0 color literals outside tokens.css, 0 !important declarations, 0 undefined class names, 0 inline styles.`);
