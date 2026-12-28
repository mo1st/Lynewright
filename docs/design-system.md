# Lynewright interface standard

This standard applies to new screens, settings, and integration configuration.
Existing permissions and backend behavior remain authoritative. Integrations
use the host's visual language and interaction patterns.

## Design direction

Lynewright is an operational workspace: configure tools, review work, and
diagnose failures. Use quiet surfaces, clear hierarchy, readable information,
and explicit actions. Color communicates state or a primary action. Technical
details remain available without dominating the main task.

## Information architecture

- Group navigation by user task. Settings uses **Intelligence**, **Connections**,
  and **Administration**. Add destinations to an appropriate existing group.
- Use real links for routes, preserve deep links and browser history, and mark
  the active destination with `aria-current="page"`. Reserve tabs for related
  views within a page.
- Keep external assistant access distinct from internal operator configuration.
  Separate configuration, activity, approvals, and schedules.
- Hide administrator destinations from non-administrators while retaining server
  authorization. Never present instance-wide settings as project-only changes.

## How the language is applied: four layers

Styling is decided in four places, each one building on the one before. A new
screen, dialog, plug-in panel or project output follows the language without
extra work, because the first three layers apply to it before it adds anything.

| Layer | File | What it decides |
| --- | --- | --- |
| 1. Tokens | `frontend/src/styles/tokens.css` | Colours, type sizes, spacing, radius, motion. The only place a colour is written. |
| 2. Elements | `frontend/src/styles/elements.css` | How plain HTML looks and flows: fields, labels, tick boxes, tables, code, media. Nothing may burst its box; things that follow each other get space. |
| 3. Patterns | `frontend/src/styles/patterns.css` | The arrangements every screen is made of: stack, cluster, field grid, split, surface, note, output, table frame. |
| 4. Components | `frontend/src/components/ui` + CSS Modules | Buttons, dialogs, tables, badges and feature-specific layout. |

Layers 2 and 3 are written with `:where()`, so they carry no weight: a component
class always wins, and no rule there ever needs `!important` or an exception.

### Patterns

Use the component; the class name is the same rule for markup that cannot use it.

| Need | Component | Class |
| --- | --- | --- |
| Things under each other | `<Stack gap="tight\|snug\|loose">` | `ui-stack` |
| Buttons, chips or filters beside each other that wrap | `<Cluster align="end\|between">` | `ui-cluster` |
| Fields in as many equal columns as fit | `<FieldGrid>` (+ `<FieldAction>`, `ui-wide`) | `ui-field-grid` |
| Title on one side, action on the other | `<Split>` | `ui-split` |
| One raised box per group; a quiet row inside it | `<Surface tone="quiet">` | `ui-surface` |
| A message about the thing next to it | `<Note tone="success\|warning\|danger">` | `ui-note` |
| Muted, eyebrow, mono, title or truncated text | `<Text role="…">` | `ui-muted`, `ui-eyebrow`, `ui-mono`, `ui-title`, `ui-truncate` |
| Data or text a project or tool produced | `<CodeBlock value={…}>` | `ui-code`, `ui-output` |

Screens written before the component library use older class names
(`settings-grid`, `alert-field`, `action-group`, …). Each is listed in
`patterns.css` beside the pattern it means, so they follow the same rules. When
you touch such a screen, prefer moving it to the components.

### What a project's output gets

Run output, review items and tool results are shown through the same layers:
text and JSON in a bounded, scrollable block that wraps long values; images,
video, audio and embedded documents sized to their frame; tables that scroll
inside their own frame. A stage does not need to format its output for the
dashboard, and cannot break the page with a long value.

### Guards

- `npm run test:styles` fails on: a class name that no stylesheet defines (the
  cause of screens falling back to raw browser layout), an inline `style` in a
  screen (computed chart values excepted), a colour outside `tokens.css`, or
  `!important`.
- `e2e/layout.spec.ts` opens every page, every tab and every form at desktop,
  tablet and phone width and fails when anything overlaps, pokes out of its box,
  is squeezed, or makes the page scroll sideways. It measures the rendered page
  with `src/lib/layoutAudit.ts`. Add a new page to its `routes` list.
- The development-only `/design` page shows every component, the patterns and
  plain HTML in both themes.

## Shared building blocks

Use `frontend/src/components/ui` for controls, tables, dialogs, badges, feedback,
and page states. Settings surfaces use `SettingsSection.tsx`; Settings navigation
and context live in `SettingsWorkspace.tsx`. Feature styles use CSS Modules.

```tsx
<SettingsSection
  title="Connections"
  description="Connect services used by this integration."
  actions={<Button variant="primary" onClick={openCreate}>Add connection</Button>}
>
  <FormField label="Connection name" htmlFor="connection-name" required>
    <Input id="connection-name" value={name} onChange={handleName} required />
  </FormField>
</SettingsSection>
```

Integrations declare operations, schemas, connection fields, and media metadata
through the existing integration system. Prefer the host's generic configuration
renderer. A custom UI must reuse these same primitives; ordinary configuration
does not need an independently styled mini-application.

## Visual language

| Element | Rule |
| --- | --- |
| Colors | Semantic variables from `styles/tokens.css`; no feature color literals |
| Typography | Existing sans/mono tokens; page heading 24 px, section heading 16–20 px, body 14–16 px, metadata 12–13 px |
| Spacing | Existing 4 px scale; 12–20 px between related fields, 20–32 px between sections |
| Surfaces | One raised surface per meaningful section; restrained borders, radius and shadows |
| Controls | Shared primitives, visible labels, consistent borders and focus rings |
| Icons | Lucide, consistently sized; decorative icons hidden from assistive technology |
| Motion | Existing duration/easing tokens and reduced-motion behavior; no decorative form movement |

Support both themes through semantic roles. Muted decorative dividers must not
weaken text, control, or focus contrast. Do not remove keyboard focus indicators.

## Forms and actions

1. Tie visible labels to unique control IDs. Placeholders are examples, not labels.
2. Keep normal setup visible. Put optional routing preferences and diagnostics
   behind clearly named disclosures, without hiding required setup fields.
3. Use one or two columns for related fields; long URLs and values get full width.
4. Use an explicit primary verb and one primary action per form or section.
   Save and connection testing are distinct operations with distinct feedback.
5. Preserve entered values on failure, keep errors near the task, and provide a
   recovery action. Do not show an empty editable form after initial loading fails.
6. Do not dismiss a saving dialog. Use shared focus management and keyboard
   dismissal; long forms must remain usable on small screens.
7. Clear secret inputs on close. Generated access tokens use the existing
   one-time disclosure flow. Never expose secrets through list views or logs.
8. Destructive actions explain consequences and require confirmation. Pending or
   failed reference checks must not enable removal.

## Tables and technical details

Show identity, state, and the few values needed for the next decision. Combine
duplicate labels. Disclose secondary user-management actions instead of showing
five buttons in every row. Include status text, not color alone; configured,
enabled, connected, and verified are different states.

Code/log blocks are bounded and scrollable. Identifiers wrap, and tables own
their horizontal scrolling instead of overflowing the page. Technical metadata
is available in expandable detail without replacing a readable summary.

## Required states and responsive behavior

Every data-backed panel accounts for loading, empty, populated, error, permission
denied, saving, and saved states. Stale responses must not update another
project's view or enable actions for the wrong item.

Use semantic headings, keyboard navigation, visible focus, and announced errors
and statuses. Touch targets use the shared target-size token. At phone widths,
Settings navigation uses a compact grouped selector, fields become one column, and
actions wrap. Do not hide essential information to make a screenshot fit.

## Contribution checklist

- Reuse a component before adding another. Shared primitives serve multiple features.
- Compose the patterns (Stack, Cluster, FieldGrid…) for spacing; never margins or
  inline styles. Use CSS Modules and tokens. Avoid global overrides and `!important`. Legacy selector bridges stay scoped to their owning component.
- Preserve route compatibility, permissions, API behavior and accessible semantics.
- Document state handling and configuration scope in UI change descriptions.
- Build with `npm run build`. The static policy runs with
  `node scripts/check-styles.mjs`. Run tests when the task requests them.
- Inspect wide/narrow layouts, both themes, keyboard use, and a failure state when
  browser access is available. Report what was not verified.

The style guard enforces the file locations, token-only colors, the ban on
`!important` and inline styles, and that every class name used is defined; the
layout walk checks overlap and overflow on the rendered pages. The other rules require review; this document does not claim
automated accessibility certification.
