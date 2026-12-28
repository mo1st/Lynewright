import type { HTMLAttributes, ReactNode } from "react";

/**
 * The layout patterns of the design language as components. Their rules live
 * in styles/patterns.css, so a screen built from these cannot drift: spacing,
 * wrapping and shrink behaviour are decided once.
 */
type Base = Omit<HTMLAttributes<HTMLElement>, "className"> & { children?: ReactNode; className?: string };
const join = (...parts: Array<string | false | undefined>) => parts.filter(Boolean).join(" ");

/** Things under each other. `gap`: tight 4px, snug 8px, default 16px, loose 24px. */
export function Stack({ gap, as: Tag = "div", className, ...rest }: Base & { gap?: "tight" | "snug" | "loose"; as?: "div" | "section" | "ul" | "ol" | "form" | "fieldset" }) {
  return <Tag {...(rest as object)} data-gap={gap} className={join("ui-stack", className)} />;
}

/** Things beside each other that wrap when space runs out (buttons, chips, filters). */
export function Cluster({ align, className, ...rest }: Base & { align?: "end" | "between" }) {
  return <div {...rest} data-align={align} className={join("ui-cluster", className)} />;
}

/** Fields in as many equal columns as fit. Mark a full-width child with `wide`, a button beside fields with `FieldAction`. */
export function FieldGrid({ columns, className, ...rest }: Base & { columns?: 1 }) {
  return <div {...rest} data-columns={columns} className={join("ui-field-grid", className)} />;
}
export function FieldAction({ className, ...rest }: Base) {
  return <div {...rest} className={join("ui-field-action", className)} />;
}

/** A title block on one side and its action on the other. */
export function Split({ className, ...rest }: Base) {
  return <div {...rest} className={join("ui-split", className)} />;
}

/** One raised box per meaningful group. `tone="quiet"` for a row inside another surface. */
export function Surface({ tone, as: Tag = "div", className, ...rest }: Base & { tone?: "quiet"; as?: "div" | "section" | "article" | "li" }) {
  return <Tag {...(rest as object)} data-tone={tone} className={join("ui-surface", className)} />;
}

/** A short message about the thing next to it. */
export function Note({ tone, className, role, ...rest }: Base & { tone?: "success" | "warning" | "danger" }) {
  return <p {...rest} role={role ?? (tone === "danger" ? "alert" : "status")} data-tone={tone} className={join("ui-note", className)} />;
}

/** Text in one of the language's roles. */
export function Text({ role: textRole = "muted", as: Tag = "span", className, ...rest }: Omit<Base, "role"> & { role?: "muted" | "eyebrow" | "mono" | "title" | "truncate"; as?: "span" | "p" | "small" | "div" | "strong" }) {
  return <Tag {...(rest as object)} className={join(`ui-${textRole}`, className)} />;
}

/** Data or text produced by a project or a tool: bounded, scrollable, wraps long values. */
export function CodeBlock({ value, className, label }: { value: unknown; className?: string; label?: string }) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return <pre className={join("ui-code", className)} aria-label={label} tabIndex={0}>{text}</pre>;
}
