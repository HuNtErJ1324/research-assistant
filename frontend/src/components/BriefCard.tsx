import { useRef } from "react";
import { useBriefFeedback, usePatchPaper } from "../api/queries";
import type { BriefItem, Feedback, PaperStatus } from "../api/types";
import { alphaxivUrl, authorsShort, fmtDate, pdfUrl, STATUS_LABEL } from "../lib/format";
import { AddToProjectMenu } from "./AddToProject";
import { Icon } from "./Icon";
import { Markdown } from "./Markdown";
import { PaperLink } from "./PaperNav";
import { useToast } from "./Toast";
import { StatusSelect } from "./ui";

/** Clicks on the card's main button closer together than this are one (double-)click. */
const DOUBLE_CLICK_MS = 700;

function shortTitle(title: string): string {
  return title.length > 48 ? `${title.slice(0, 46).trimEnd()}…` : title;
}

/** One paper in a brief: why it was picked, what to look for, and quick actions. */
export function BriefCard({ item, large = false }: { item: BriefItem; large?: boolean }) {
  const p = item.paper;
  const patch = usePatchPaper();
  const feedback = useBriefFeedback();
  const minutes = item.est_minutes ?? p.est_minutes;
  const toggle = (f: Feedback) => feedback.mutate({ item, feedback: item.feedback === f ? null : f });
  const absUrl = alphaxivUrl(p);
  const pdf = pdfUrl(p);
  const toast = useToast();
  const lastMainClick = useRef(0);

  /** Change the status and offer a one-click Undo back to the status it had before. */
  const setStatus = (next: PaperStatus) => {
    const prev = p.status;
    if (next === prev) return;
    patch.mutate(
      { id: p.id, patch: { status: next } },
      {
        onSuccess: () =>
          toast.success(`“${shortTitle(p.title)}” → ${STATUS_LABEL[next]}`, {
            label: "Undo",
            onClick: () => patch.mutate({ id: p.id, patch: { status: prev } }),
          }),
      },
    );
  };

  /** The main button changes under the pointer (Start reading → Mark done), so a double-click must not
   * count twice. */
  const mainClick = (next: PaperStatus) => {
    const now = Date.now();
    if (now - lastMainClick.current < DOUBLE_CLICK_MS) return;
    lastMainClick.current = now;
    setStatus(next);
  };

  if (item.feedback === "dismissed") {
    return (
      <article className="card brief-card dismissed" aria-label={`Dismissed: ${p.title}`}>
        <span className="paper-title-sm">{p.title}</span>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => toggle("dismissed")}>
          Undo dismiss
        </button>
      </article>
    );
  }

  const primary =
    p.status === "reading" ? (
      <button type="button" className="btn btn-primary btn-sm" onClick={() => mainClick("done")}>
        <Icon name="check" /> Mark done
      </button>
    ) : p.status === "done" ? (
      <button
        type="button"
        className="done-mark"
        title="Not finished? Move it back to Reading"
        aria-label="Read. Click to move back to Reading"
        onClick={() => mainClick("reading")}
      >
        <Icon name="check" /> Read
      </button>
    ) : (
      <button type="button" className="btn btn-primary btn-sm" onClick={() => mainClick("reading")}>
        <Icon name="read" /> Start reading
      </button>
    );

  return (
    <article className={`card brief-card${large ? " focus" : ""}`}>
      <h3 className={large ? "paper-title paper-title-lg" : "paper-title"}>
        <PaperLink id={p.id}>{p.title}</PaperLink>
      </h3>
      <div className="meta">
        {p.authors.length > 0 && <span className="meta-authors">{authorsShort(p.authors, large ? 4 : 3)}</span>}
        {p.published_date && <span>{fmtDate(p.published_date)}</span>}
        {minutes != null && <span>~{minutes} min</span>}
        {p.status !== "inbox" && <StatusSelect value={p.status} label="Reading status" onChange={setStatus} />}
      </div>

      <Markdown className="why">{item.reason}</Markdown>

      {item.takeaways.length > 0 && (
        <ul className="takeaways">
          {item.takeaways.map((t, i) => (
            <li key={i}>
              <Markdown inline>{t}</Markdown>
            </li>
          ))}
        </ul>
      )}

      {item.connects_to.length > 0 && (
        <div className="chips" aria-label="Connects to">
          {item.connects_to.map((c) => (
            <span key={c} className="chip chip-soft">
              {c}
            </span>
          ))}
        </div>
      )}

      <div className="card-actions">
        {primary}
        {(p.status === "inbox" || item.feedback === "saved") && (
          <button
            type="button"
            className={`btn btn-sm${item.feedback === "saved" ? " is-on" : ""}`}
            aria-pressed={item.feedback === "saved"}
            onClick={() => toggle("saved")}
          >
            <Icon name="bookmark" filled={item.feedback === "saved"} />
            {item.feedback === "saved" ? "Saved" : "Save to list"}
          </button>
        )}
        <button
          type="button"
          className={`icon-btn${item.feedback === "up" ? " is-on" : ""}`}
          aria-pressed={item.feedback === "up"}
          aria-label="More like this"
          title="More like this"
          onClick={() => toggle("up")}
        >
          <Icon name="up" />
        </button>
        <button
          type="button"
          className={`icon-btn${item.feedback === "down" ? " is-on is-neg" : ""}`}
          aria-pressed={item.feedback === "down"}
          aria-label="Less like this"
          title="Less like this"
          onClick={() => toggle("down")}
        >
          <Icon name="down" />
        </button>
        <button
          type="button"
          className="icon-btn"
          aria-label="Dismiss"
          title="Dismiss"
          onClick={() => toggle("dismissed")}
        >
          <Icon name="x" />
        </button>
        <AddToProjectMenu paperIds={[p.id]} statuses={["active"]} variant="icon" />
        <span className="spacer" />
        {absUrl && (
          <a
            className="btn btn-ghost btn-sm"
            href={absUrl}
            target="_blank"
            rel="noopener noreferrer"
            aria-label="Open on alphaXiv"
          >
            <Icon name="external" /> <span className="hide-sm">alphaXiv</span>
          </a>
        )}
        {pdf && (
          <a className="btn btn-ghost btn-sm" href={pdf} target="_blank" rel="noopener noreferrer">
            <Icon name="pdf" /> PDF
          </a>
        )}
      </div>
    </article>
  );
}
