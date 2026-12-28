import { CircleHelp } from "lucide-react";
import { helpPath, TOPIC_BY_PAGE, type AreaPage } from "../../navigation";
import { followHelpLink } from "./Markdown";
import styles from "./Help.module.css";

/** The "?" above a page, leading to the help topic that fits it. */
export function HelpLink({ page }: { page: AreaPage }) {
  const topic = TOPIC_BY_PAGE[page];
  if (!topic) return null;
  const path = helpPath(topic);
  return <div className={styles.linkRow}><a className={styles.link} href={path} onClick={(event) => followHelpLink(event, path)}><CircleHelp size={16} aria-hidden="true" />Help with this page</a></div>;
}
