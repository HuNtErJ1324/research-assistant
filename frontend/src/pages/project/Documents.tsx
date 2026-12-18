import { useState } from "react";
import { Link } from "react-router-dom";
import { useCreateNote, useSources } from "../../api/queries";
import type { Project } from "../../api/types";
import { DocumentRow, SOURCE_KIND_ICON } from "../../components/DocBits";
import { Icon, Spinner } from "../../components/Icon";
import { EmptyState } from "../../components/ui";
import { AddSourceForm } from "../settings/Sources";

const SHOWN = 8;

/** The project's notes and synced manuscripts; "New note" and "Add source" with the project preset. */
export function DocumentsSection({ p }: { p: Project }) {
  const create = useCreateNote();
  const sources = useSources();
  const [adding, setAdding] = useState(false);
  const [all, setAll] = useState(false);
  const docs = p.documents ?? [];
  const shown = all ? docs : docs.slice(0, SHOWN);
  const mine = (sources.data ?? []).filter((s) => s.project?.id === p.id);

  const newNote = () => create.mutate({ title: "Untitled note", project_id: p.id });

  return (
    <section className="paper-section" aria-labelledby="pdocs-h">
      <div className="section-head">
        <h2 id="pdocs-h" className="section-title">
          <Icon name="note" size={16} /> Documents <span className="count">{docs.length}</span>
        </h2>
        <div className="section-actions">
          <button type="button" className={`btn btn-sm${adding ? " is-on" : ""}`} onClick={() => setAdding((v) => !v)} aria-expanded={adding}>
            <Icon name="link" /> Add source
          </button>
          <button type="button" className="btn btn-sm btn-primary" onClick={newNote} disabled={create.isPending}>
            {create.isPending ? <Spinner /> : <Icon name="plus" />} New note
          </button>
        </div>
      </div>

      {adding && (
        <div className="card proj-add">
          <AddSourceForm projectId={p.id} onDone={() => setAdding(false)} />
        </div>
      )}

      {mine.length > 0 && (
        <p className="muted small proj-sources">
          Synced from{" "}
          {mine.map((s, i) => (
            <span key={s.id}>
              {i > 0 && ", "}
              <Icon name={SOURCE_KIND_ICON[s.kind]} size={13} /> {s.name}
            </span>
          ))}{" "}
          · <Link to="/settings#sources">Manage sources</Link>
        </p>
      )}

      {docs.length === 0 ? (
        !adding && (
          <EmptyState icon="note" title="No documents yet">
            <p>
              Notes you write for this project, and its manuscript from Overleaf, GitHub or Google Drive (add it as a
              source), show up here — and in search and for coding agents.
            </p>
          </EmptyState>
        )
      ) : (
        <>
          <ul className="paper-list">
            {shown.map((d) => (
              <DocumentRow key={d.id} doc={d} showProject={false} />
            ))}
          </ul>
          {docs.length > SHOWN && (
            <div className="proj-docs-more">
              <button type="button" className="link-btn small" onClick={() => setAll(!all)} aria-expanded={all}>
                {all ? "Show fewer" : `Show all ${docs.length}`}
              </button>
              <Link to={`/notes?project=${p.id}`} className="small">
                Open in Notes →
              </Link>
            </div>
          )}
        </>
      )}
    </section>
  );
}
