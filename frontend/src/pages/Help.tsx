import { useCallback, useEffect, useState } from "react";
import { helpApi, type HelpTopic, type HelpTopicCard } from "../api/helpClient";
import { PageHeader, PageState } from "../components/ui";
import { followHelpLink, Markdown } from "../components/help/Markdown";
import { helpPath } from "../navigation";
import styles from "../components/help/Help.module.css";

type Loaded = { id: string; topics: HelpTopicCard[]; topic: HelpTopic | null; message: string };

export default function Help({ topicId = "" }: { topicId?: string }) {
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setError("");
    const request = topicId
      ? helpApi.topic(topicId).then((topic) => ({ id: topicId, topics: [], topic, message: "" }))
      : helpApi.topics().then((list) => ({ id: "", topics: list.topics, topic: null, message: list.message }));
    request.then((result) => { if (active) setLoaded(result); })
      .catch((reason) => { if (active) setError(reason instanceof Error ? reason.message : "Help could not be loaded."); });
    return () => { active = false; };
  }, [topicId, attempt]);

  const current = loaded?.id === topicId ? loaded : null;
  return <>
    <PageHeader title={current?.topic?.title ?? "Help"} description={current?.topic?.summary ?? "What to do, in plain words."} />
    {topicId ? <p><a className={styles.link} href="/help" onClick={(event) => followHelpLink(event, "/help")}>All help topics</a></p> : null}
    {error ? <PageState kind="error" message={error} actionLabel="Try again" onAction={retry} />
      : !current ? <p role="status">Loading help…</p>
        : current.topic ? <article className={styles.article}><Markdown source={current.topic.body} /></article>
          : current.topics.length ? <ul className={styles.topics}>{current.topics.map((topic) => {
            const path = helpPath(topic.id);
            return <li key={topic.id}><a className={styles.topic} href={path} onClick={(event) => followHelpLink(event, path)}><strong>{topic.title}</strong><span>{topic.summary}</span></a></li>;
          })}</ul>
            : <PageState kind="empty" title="No help pages" message={current.message} />}
  </>;
}
