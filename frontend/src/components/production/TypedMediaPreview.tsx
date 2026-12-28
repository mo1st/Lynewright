import { useState } from "react";
import { RefreshCw } from "lucide-react";
import { Button } from "../ui";
import styles from "./TypedMediaPreview.module.css";

type TypedMediaPreviewProps = {
  kind: string;
  label: string;
  mime: string;
  value: string;
  /** Told when the media cannot be shown, and again when a retry works. */
  onAvailable?: (available: boolean) => void;
  /** Runs with a retry, for a page that can ask for a fresh link. */
  onRetry?: () => void;
};

function isExternalUrl(value: string): boolean {
  try {
    return ["http:", "https:"].includes(new URL(value).protocol);
  } catch {
    return false;
  }
}

/** The preview type for a stored file, so a video is a player and not only a download. */
export function previewKind(contentType: string): string {
  const [type] = contentType.split("/");
  return ["image", "video", "audio"].includes(type) || contentType === "application/pdf" ? type : "download";
}

export default function TypedMediaPreview({ kind, label, mime, value, onAvailable, onRetry }: TypedMediaPreviewProps) {
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const mediaType = mime || kind;
  const report = (available: boolean) => { setFailed(!available); onAvailable?.(available); };
  if (!isExternalUrl(value)) return <span>{value || "Available"}</span>;
  if (kind === "download") return <a href={value} download>{`Download ${label}`}</a>;
  if (failed) return <div className={styles.failed} role="alert">
    <p><strong>Preview could not load.</strong> {label}</p>
    <Button variant="secondary" size="sm" icon={<RefreshCw size={16} />} onClick={() => { setFailed(false); setAttempt((count) => count + 1); onRetry?.(); }}>Retry</Button>
  </div>;
  const watch = { src: value, onError: () => report(false) };
  if (kind === "image" || mediaType.startsWith("image/")) return <img key={attempt} {...watch} alt={label} loading={onAvailable ? "eager" : "lazy"} onLoad={() => report(true)} />;
  // Reading only the length of a video is enough to know that it can be played.
  const preload = onAvailable ? "metadata" : "none";
  if (kind === "audio" || mediaType.startsWith("audio/")) return <audio key={attempt} {...watch} controls preload={preload} onLoadedMetadata={() => report(true)}>{label}</audio>;
  if (kind === "video" || mediaType.startsWith("video/")) return <video key={attempt} {...watch} controls preload={preload} onLoadedMetadata={() => report(true)}>{label}</video>;
  if (mediaType === "application/pdf") return <iframe title={label} src={value} loading="lazy" />;
  return <a href={value} target="_blank" rel="noreferrer">Open output</a>;
}
