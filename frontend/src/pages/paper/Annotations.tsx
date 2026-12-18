import { useState, type CSSProperties } from "react";
import type { PaperAnnotation, PaperDetail } from "../../api/types";
import { Icon } from "../../components/Icon";
import { ANNOTATION_SOURCE_LABEL, fmtDateTime, relTime, safeColor } from "../../lib/format";

const SHOWN = 8;

/** "Your highlights & notes": Zotero and alphaXiv annotations (read-only mirrors), in reading order. */
export function AnnotationsSection({ paper }: { paper: PaperDetail }) {
  const [all, setAll] = useState(false);
  const items = paper.annotations ?? [];
  if (!items.length) return null;
  const shown = all ? items : items.slice(0, SHOWN);
  const sources = [...new Set(items.map((a) => ANNOTATION_SOURCE_LABEL[a.source] ?? a.source))].join(" and ");

  return (
    <section className="paper-section" aria-labelledby="ann-h">
      <h2 id="ann-h" className="section-title">
        <Icon name="highlight" size={16} /> Your highlights &amp; notes <span className="count">{items.length}</span>
      </h2>
      <p className="muted small">From {sources}. Edit them there; changes arrive with the next sync.</p>
      <ul className="ann-list">
        {shown.map((a) => (
          <AnnotationItem key={a.id} a={a} />
        ))}
      </ul>
      {items.length > SHOWN && (
        <button type="button" className="link-btn small ann-more" onClick={() => setAll(!all)} aria-expanded={all}>
          {all ? "Show fewer" : `Show all ${items.length}`}
        </button>
      )}
    </section>
  );
}

function AnnotationItem({ a }: { a: PaperAnnotation }) {
  const color = safeColor(a.color);
  const when = a.updated_at ?? a.created_at;
  const style = color ? ({ "--ann": color } as CSSProperties) : undefined;
  const text = a.text.trim();
  return (
    <li className={`ann ann-${a.kind}`} style={style}>
      <div className="meta ann-meta">
        <span className={`pill ann-source ann-${a.source}`}>
          <Icon name={a.source === "zotero" ? "zotero" : "library"} size={12} />
          {ANNOTATION_SOURCE_LABEL[a.source] ?? a.source}
        </span>
        <span>
          {color && <span className="ann-swatch" title={`Colour ${color}`} aria-hidden="true" />}
          {a.kind === "highlight" ? "Highlight" : "Note"}
        </span>
        {a.location && <span>{a.location}</span>}
        {when && (
          <time dateTime={when} title={fmtDateTime(when)}>
            {relTime(when)}
          </time>
        )}
      </div>
      {a.kind === "highlight" ? (
        text ? (
          <blockquote className="ann-quote">{text}</blockquote>
        ) : (
          <p className="muted small">(an area highlight without text)</p>
        )
      ) : (
        text && <p className="ann-text">{text}</p>
      )}
      {a.comment.trim() && <p className="ann-comment">{a.comment.trim()}</p>}
    </li>
  );
}
