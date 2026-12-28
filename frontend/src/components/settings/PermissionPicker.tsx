import { ChevronDown } from "lucide-react";
import type { PermissionArea, PermissionGuide } from "../../api/assistantsClient";
import { Badge, Button, Checkbox } from "../ui";
import styles from "./PermissionPicker.module.css";

/** The areas for these permissions, in the order given. A permission the guide does not know counts as one that can change things. */
export function areasFor(guide: PermissionGuide, scopes: string[]): PermissionArea[] {
  const found = new Map<string, PermissionArea>();
  for (const scope of scopes) {
    const id = scope.split(":")[0];
    const known = guide.areas.find((area) => area.id === id);
    const area = found.get(id) ?? { id, label: known?.label ?? id.replaceAll("_", " "), description: known?.description ?? "Additional permissions.", permissions: [] };
    area.permissions.push(known?.permissions.find((item) => item.id === scope) ?? { id: scope, label: scope, level: "powerful", read_only: false });
    found.set(id, area);
  }
  return [...found.values()];
}

export function changesThings(guide: PermissionGuide, scope: string): boolean {
  return !guide.areas.some((area) => area.permissions.some((item) => item.id === scope && item.read_only));
}

type Props = {
  guide: PermissionGuide;
  /** Every permission that can be shown here. */
  scopes: string[];
  selected: string[];
  onChange: (selected: string[]) => void;
  disabled?: boolean;
  /** Permissions that cannot be switched on by this person. */
  locked?: ReadonlySet<string>;
};

export function PermissionPicker({ guide, scopes, selected, onChange, disabled, locked }: Props) {
  const chosen = new Set(selected);
  const allowed = scopes.filter((scope) => !locked?.has(scope));
  return <div className={styles.picker}>
    <ul className={styles.presets} aria-label="Ready-made choices">{guide.presets.map((preset) => <li key={preset.id}>
      <Button variant="secondary" size="sm" type="button" disabled={disabled} onClick={() => onChange(allowed.filter((scope) => preset.permissions.includes(scope)))}>{preset.label}</Button>
      <span>{preset.description}</span>
    </li>)}</ul>
    <p className={styles.count} role="status" aria-live="polite">{selected.length} of {scopes.length} selected</p>
    <div className={styles.groups}>{areasFor(guide, scopes).map((area) => {
      const ids = area.permissions.map((item) => item.id);
      const count = ids.filter((id) => chosen.has(id)).length;
      const open = ids.filter((id) => !locked?.has(id));
      const all = open.length > 0 && open.every((id) => chosen.has(id));
      return <details className={styles.group} key={area.id}>
        <summary><ChevronDown className={styles.chevron} size={17} aria-hidden="true" />
          <span className={styles.groupTitle}><strong>{area.label}</strong><small>{area.description}</small></span>
          <span className={styles.groupCount}>{count}/{ids.length}<span className={styles.srOnly}> selected</span></span>
        </summary>
        <div className={styles.groupBody}>
          <div className={styles.groupActions}><span>{count} selected</span><Button size="sm" variant="ghost" type="button" disabled={disabled || (!all && !open.length)}
            onClick={() => onChange(all || count === ids.length ? selected.filter((id) => !ids.includes(id)) : [...new Set([...selected, ...open])])}>{all || count === ids.length ? `Clear ${area.label}` : `Select ${area.label}`}</Button></div>
          {area.permissions.map((item) => <Checkbox key={item.id} className={styles.permission} checked={chosen.has(item.id)} disabled={disabled || (locked?.has(item.id) && !chosen.has(item.id))}
            onChange={() => onChange(chosen.has(item.id) ? selected.filter((id) => id !== item.id) : [...selected, item.id])}
            label={<span className={styles.permissionContent}>
              <span className={styles.permissionHeading}><strong>{item.label}</strong><Badge tone={item.read_only ? "neutral" : "warning"}>{item.read_only ? "Read" : "Action"}</Badge></span>
              <code>{item.id}</code>
            </span>} />)}
        </div>
      </details>;
    })}</div>
  </div>;
}
