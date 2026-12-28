import type { ComponentProps } from "react";
import { Section } from "../ui";
import styles from "./Settings.module.css";

/** Shared settings surface. New integrations should reuse the same hierarchy. */
export function SettingsSection({ className = "", ...props }: ComponentProps<typeof Section>) {
  return <Section {...props} className={`${styles.surface} ${className}`} />;
}
