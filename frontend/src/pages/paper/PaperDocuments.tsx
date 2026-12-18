import { Link } from "react-router-dom";
import { useCreateNote } from "../../api/queries";
import type { PaperDetail } from "../../api/types";
import { DocKindBadge, notePath } from "../../components/DocBits";
import { Icon, Spinner } from "../../components/Icon";
import { truncate } from "../../lib/format";

/** Notes and documents about (or citing) this paper, plus "New note about this paper". */
export function PaperDocuments({ paper }: { paper: PaperDetail }) {
  const create = useCreateNote();
  const docs = paper.documents ?? [];

  return (
    <section className="paper-section" aria-labelledby="docs-h">
      <div className="section-head">
        <h2 id="docs-h" className="section-title">
          <Icon name="note" size={16} /> Notes &amp; documents {docs.length > 0 && <span className="count">{docs.length}</span>}
        </h2>
        <div className="section-actions">
          <button
            type="button"
            className="btn btn-sm"
            disabled={create.isPending}
            onClick={() => create.mutate({ title: truncate(`Notes on ${paper.title}`, 300), paper_ids: [paper.id] })}
          >
            {create.isPending ? <Spinner /> : <Icon name="plus" />} New note about this paper
          </button>
        </div>
      </div>
      {docs.length === 0 ? (
        <p className="muted small">No notes or documents link to this paper yet.</p>
      ) : (
        <ul className="compact-list doc-refs">
          {docs.map((d) => (
            <li key={`${d.id}-${d.relation ?? ""}`}>
              <Link to={notePath(d.id)} className="paper-title-sm">
                {d.title}
              </Link>
              <DocKindBadge kind={d.kind} />
              {d.relation && <span className="muted small">{d.relation === "cites" ? "cites this paper" : "about this paper"}</span>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
