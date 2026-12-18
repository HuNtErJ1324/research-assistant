/** Small pieces shared by the notes list, search results, the project page and the paper page. */
import { Link } from "react-router-dom";
import type { DocSourceKind, DocumentKind, DocumentSummary } from "../api/types";
import { DOC_KIND_LABEL, fmtDateTime, pluralize, relTime, SOURCE_KIND_LABEL } from "../lib/format";
import { Icon, type IconName } from "./Icon";

export const DOC_KIND_ICON: Record<DocumentKind, IconName> = {
  note: "note",
  gdoc: "cloud",
  latex: "code",
  file: "note",
  zotero_note: "zotero",
};

export const SOURCE_KIND_ICON: Record<DocSourceKind, IconName> = { gdrive: "cloud", git: "git" };

export const notePath = (id: number) => `/notes/${id}`;

/** "Note" / "Google Doc" / "LaTeX" … as a pill with a coloured marker. */
export function DocKindBadge({ kind }: { kind: DocumentKind }) {
  return <span className={`pill doc-kind kind-${kind}`}>{DOC_KIND_LABEL[kind]}</span>;
}

/** Where a synced document comes from: "Google Drive · Thesis folder". */
export function SourceLabel({ kind, name }: { kind: DocSourceKind; name: string }) {
  return (
    <span title={`${SOURCE_KIND_LABEL[kind]}: ${name}`}>
      <Icon name={SOURCE_KIND_ICON[kind]} size={13} />
      <span className="sr-only">{SOURCE_KIND_LABEL[kind]}: </span>
      {name}
    </span>
  );
}

/** One document in a list (notes page, search results, project page). */
export function DocumentRow({ doc, showProject = true }: { doc: DocumentSummary; showProject?: boolean }) {
  const changed = doc.modified_at ?? doc.updated_at;
  return (
    <li className="paper-row doc-row">
      <div className="paper-row-main">
        <div className="paper-row-top">
          <h3 className="paper-title">
            <Link to={notePath(doc.id)}>{doc.title}</Link>
          </h3>
          <DocKindBadge kind={doc.kind} />
        </div>
        <div className="meta">
          {showProject && doc.project && (
            <span>
              <Icon name="projects" size={13} />
              <Link to={`/projects/${doc.project.id}`}>{doc.project.name}</Link>
            </span>
          )}
          {doc.source && <SourceLabel kind={doc.source.kind} name={doc.source.name} />}
          {doc.kind === "zotero_note" && !doc.source && (
            <span>
              <Icon name="zotero" size={13} /> Zotero
            </span>
          )}
          {doc.paper_count > 0 && <span>{pluralize(doc.paper_count, "paper")}</span>}
          <span title={fmtDateTime(changed)}>
            {doc.editable ? "edited" : "changed"} {relTime(changed)}
          </span>
          {doc.origin === "mcp" && <span title="Written by a coding agent over MCP">by an agent</span>}
        </div>
        {doc.excerpt && <p className="snippet doc-excerpt">{doc.excerpt}</p>}
      </div>
    </li>
  );
}
