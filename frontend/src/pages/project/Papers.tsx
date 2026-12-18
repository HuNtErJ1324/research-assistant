import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api } from "../../api/client";
import { qk, storeProject } from "../../api/queries";
import type { Project, ProjectPaper, ProjectRole } from "../../api/types";
import { Icon } from "../../components/Icon";
import { PaperLink } from "../../components/PaperNav";
import { useToast } from "../../components/Toast";
import { EmptyState } from "../../components/ui";
import { copyText } from "../../lib/files";
import { authorsShort, citeCommand, pluralize, ROLE_LABEL, yearOf } from "../../lib/format";
import { AddPapersPanel } from "./AddPapers";

const keyOf = (pp: ProjectPaper) => pp.cite_key ?? pp.paper.cite_key;

/** Role / note / remove for papers of one project, with optimistic cache updates and undo. */
function usePaperActions(p: Project) {
  const qc = useQueryClient();
  const toast = useToast();
  const key = qk.project(p.id);

  const update = (fn: (papers: ProjectPaper[]) => ProjectPaper[]) =>
    qc.setQueryData<Project>(key, (old) => {
      if (!old) return old;
      const papers = fn(old.papers);
      const cites = papers.filter((x) => x.role === "cite").length;
      return { ...old, papers, paper_count: papers.length, cite_count: cites };
    });

  const patchOne = useMutation({
    mutationFn: ({ paperId, role, note }: { paperId: string; role?: ProjectRole; note?: string }) =>
      api.patchProjectPaper(p.id, paperId, { role, note }),
    onMutate: async ({ paperId, role, note }) => {
      await qc.cancelQueries({ queryKey: key });
      const prev = qc.getQueryData<Project>(key);
      update((xs) =>
        xs.map((x) => (x.paper.id === paperId ? { ...x, ...(role ? { role } : {}), ...(note !== undefined ? { note } : {}) } : x)),
      );
      return { prev };
    },
    onError: (err, _v, ctx) => {
      if (ctx?.prev) qc.setQueryData(key, ctx.prev);
      toast.error(`Couldn't update: ${err.message}`);
    },
    onSuccess: (pp, { paperId, role }) => {
      update((xs) => xs.map((x) => (x.paper.id === paperId ? pp : x)));
      if (role) {
        qc.invalidateQueries({ queryKey: qk.projects });
        qc.invalidateQueries({ queryKey: qk.paper(paperId) });
      }
    },
  });

  /** Remove papers (optimistically) and offer an undo that restores role and note. */
  const remove = async (items: ProjectPaper[]) => {
    await qc.cancelQueries({ queryKey: key });
    const prev = qc.getQueryData<Project>(key);
    const ids = new Set(items.map((x) => x.paper.id));
    update((xs) => xs.filter((x) => !ids.has(x.paper.id)));
    const results = await Promise.allSettled(items.map((x) => api.removeProjectPaper(p.id, x.paper.id)));
    const failed = results.filter((r) => r.status === "rejected") as PromiseRejectedResult[];
    for (const x of items) qc.invalidateQueries({ queryKey: qk.paper(x.paper.id) });
    qc.invalidateQueries({ queryKey: qk.projects });
    qc.invalidateQueries({ queryKey: qk.projectSuggestions(p.id) });
    qc.invalidateQueries({ queryKey: ["papers"], refetchType: "none" });
    if (failed.length) {
      if (prev) qc.setQueryData(key, prev);
      qc.invalidateQueries({ queryKey: key });
      toast.error(`Couldn't remove ${pluralize(failed.length, "paper")}: ${(failed[0].reason as Error).message}`);
      return;
    }
    const what = items.length === 1 ? `“${items[0].paper.title}”` : pluralize(items.length, "paper");
    toast.success(`Removed ${what}`, {
      label: "Undo",
      onClick: () => void restore(items),
    });
  };

  const restore = async (items: ProjectPaper[]) => {
    try {
      let project: Project | null = null;
      for (const role of ["cite", "related"] as const) {
        const ids = items.filter((x) => x.role === role).map((x) => x.paper.id);
        if (ids.length) project = await api.addProjectPapers(p.id, { paper_ids: ids, role });
      }
      await Promise.all(items.filter((x) => x.note).map((x) => api.patchProjectPaper(p.id, x.paper.id, { note: x.note })));
      if (project) storeProject(qc, project, items.map((x) => x.paper.id));
      qc.invalidateQueries({ queryKey: key });
    } catch (err) {
      toast.error(`Couldn't restore: ${(err as Error).message}`);
      qc.invalidateQueries({ queryKey: key });
    }
  };

  const setRoleMany = async (items: ProjectPaper[], role: ProjectRole) => {
    const todo = items.filter((x) => x.role !== role);
    await Promise.all(todo.map((x) => patchOne.mutateAsync({ paperId: x.paper.id, role }).catch(() => undefined)));
  };

  return { patchOne, remove, setRoleMany };
}

export function PapersSection({ p }: { p: Project }) {
  const toast = useToast();
  const actions = usePaperActions(p);
  const [adding, setAdding] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const cites = p.papers.filter((x) => x.role === "cite");
  const related = p.papers.filter((x) => x.role === "related");
  const selectedItems = p.papers.filter((x) => selected.has(x.paper.id));

  // Drop selections of papers that left the project.
  useEffect(() => {
    setSelected((s) => {
      const ids = new Set(p.papers.map((x) => x.paper.id));
      const next = new Set([...s].filter((id) => ids.has(id)));
      return next.size === s.size ? s : next;
    });
  }, [p.papers]);

  const toggle = (ids: string[], on: boolean) =>
    setSelected((s) => {
      const n = new Set(s);
      for (const id of ids) {
        if (on) n.add(id);
        else n.delete(id);
      }
      return n;
    });

  /** Copy \cite{…} for the selection, or for every citation when nothing is selected. */
  const copyCites = async () => {
    const pool = selectedItems.length ? selectedItems : cites;
    const keys = pool.map(keyOf).filter((k): k is string => !!k);
    const missing = pool.length - keys.length;
    if (!keys.length) {
      toast.info(pool.length ? "These papers have no cite keys yet — open one to generate its BibTeX." : "No citations to copy yet.");
      return;
    }
    const ok = await copyText(citeCommand(keys));
    if (!ok) toast.error("Couldn't copy — your browser blocked clipboard access.");
    else toast.success(`Copied \\cite{…} with ${pluralize(keys.length, "key")}${missing ? ` (${missing} without a key skipped)` : ""}`);
  };

  const scope = selectedItems.length ? `${selectedItems.length} selected` : `all ${cites.length} citations`;

  return (
    <section className="paper-section" aria-labelledby="papers-h">
      <div className="section-head">
        <h2 id="papers-h" className="section-title">
          Papers <span className="count">{p.papers.length}</span>
        </h2>
        <div className="section-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void copyCites()}
            disabled={!p.papers.length}
            title={`Copy \\cite{…} for ${scope}`}
          >
            <Icon name="quote" /> Copy \cite
            <span className="sr-only"> for {scope}</span>
          </button>
          <button type="button" className={`btn btn-sm btn-primary${adding ? " is-on" : ""}`} onClick={() => setAdding((v) => !v)} aria-expanded={adding}>
            <Icon name="plus" /> Add papers
          </button>
        </div>
      </div>

      {adding && <AddPapersPanel p={p} onClose={() => setAdding(false)} />}

      {selectedItems.length > 0 && (
        <div className="bulk-bar" role="toolbar" aria-label={`${selectedItems.length} selected`}>
          <strong>{selectedItems.length} selected</strong>
          <button type="button" className="btn btn-sm" onClick={() => void copyCites()}>
            <Icon name="quote" /> Copy \cite
          </button>
          <select
            aria-label="Set role of selected papers"
            value=""
            onChange={(e) => {
              const role = e.target.value as ProjectRole;
              if (role) void actions.setRoleMany(selectedItems, role);
            }}
          >
            <option value="">Role…</option>
            <option value="cite">Citation</option>
            <option value="related">Related</option>
          </select>
          <button type="button" className="btn btn-sm btn-ghost btn-danger" onClick={() => void actions.remove(selectedItems)}>
            <Icon name="x" /> Remove
          </button>
          <span className="spacer" />
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setSelected(new Set())}>
            Clear
          </button>
        </div>
      )}

      {p.papers.length === 0 ? (
        !adding && (
          <EmptyState icon="library" title="No papers yet">
            <p>Add papers from your library, paste ids, links, titles or BibTeX, or pick from the suggestions below.</p>
            <button type="button" className="btn btn-primary" onClick={() => setAdding(true)}>
              <Icon name="plus" /> Add papers
            </button>
          </EmptyState>
        )
      ) : (
        <>
          <PaperGroup
            title="Citations"
            empty="No citations yet — papers marked Cite go into the .bib export."
            items={cites}
            selected={selected}
            onToggle={toggle}
            actions={actions}
          />
          <PaperGroup
            title="Related"
            empty="Nothing marked as related reading."
            items={related}
            selected={selected}
            onToggle={toggle}
            actions={actions}
          />
        </>
      )}
    </section>
  );
}

function PaperGroup({
  title,
  empty,
  items,
  selected,
  onToggle,
  actions,
}: {
  title: string;
  empty: string;
  items: ProjectPaper[];
  selected: Set<string>;
  onToggle: (ids: string[], on: boolean) => void;
  actions: ReturnType<typeof usePaperActions>;
}) {
  const ids = items.map((x) => x.paper.id);
  const all = ids.length > 0 && ids.every((id) => selected.has(id));
  return (
    <div className="proj-group">
      <div className="proj-group-head">
        <label className="check">
          <input
            type="checkbox"
            checked={all}
            disabled={!ids.length}
            onChange={() => onToggle(ids, !all)}
            aria-label={`Select all ${title.toLowerCase()}`}
          />
        </label>
        <h3 className="control-label">
          {title} <span className="count">{items.length}</span>
        </h3>
      </div>
      {items.length === 0 ? (
        <p className="muted small proj-group-empty">{empty}</p>
      ) : (
        <ul className="paper-list proj-papers">
          {items.map((pp) => (
            <ProjectPaperRow
              key={pp.paper.id}
              pp={pp}
              selected={selected.has(pp.paper.id)}
              onToggle={(on) => onToggle([pp.paper.id], on)}
              actions={actions}
            />
          ))}
        </ul>
      )}
    </div>
  );
}

function ProjectPaperRow({
  pp,
  selected,
  onToggle,
  actions,
}: {
  pp: ProjectPaper;
  selected: boolean;
  onToggle: (on: boolean) => void;
  actions: ReturnType<typeof usePaperActions>;
}) {
  const toast = useToast();
  const paper = pp.paper;
  const key = keyOf(pp);
  const year = yearOf(paper.published_date);
  const copyKey = async () => {
    if (!key) return;
    const ok = await copyText(citeCommand([key]));
    if (ok) toast.info(`Copied \\cite{${key}}`);
    else toast.error("Couldn't copy — your browser blocked clipboard access.");
  };

  return (
    <li className={`paper-row proj-paper${selected ? " selected" : ""}`}>
      <label className="check">
        <input type="checkbox" checked={selected} onChange={(e) => onToggle(e.target.checked)} aria-label={`Select ${paper.title}`} />
      </label>
      <div className="paper-row-main">
        <div className="paper-row-top">
          <h4 className="paper-title">
            <PaperLink id={paper.id}>{paper.title}</PaperLink>
          </h4>
          <div className="proj-row-actions">
            <span className={`pill-select role-select role-${pp.role}`}>
              <select
                aria-label={`Role of ${paper.title}`}
                value={pp.role}
                onChange={(e) => actions.patchOne.mutate({ paperId: paper.id, role: e.target.value as ProjectRole })}
              >
                <option value="cite">{ROLE_LABEL.cite}</option>
                <option value="related">{ROLE_LABEL.related}</option>
              </select>
              <Icon name="chevronDown" size={12} />
            </span>
            <button
              type="button"
              className="icon-btn"
              aria-label={`Remove ${paper.title} from the project`}
              title="Remove from project"
              onClick={() => void actions.remove([pp])}
            >
              <Icon name="x" />
            </button>
          </div>
        </div>
        <div className="meta">
          {key ? (
            <button type="button" className="cite-key" onClick={() => void copyKey()} title={`Copy \\cite{${key}}`}>
              <code>{key}</code>
              <span className="sr-only">Copy \cite command</span>
            </button>
          ) : (
            <span className="muted" title="Assigned when the BibTeX entry is first needed">
              no key yet
            </span>
          )}
          {paper.authors.length > 0 && <span className="meta-authors">{authorsShort(paper.authors)}</span>}
          {paper.venue && <span className="venue">{paper.venue}</span>}
          {year && !paper.venue?.includes(year) && <span>{year}</span>}
        </div>
        <NoteField
          title={paper.title}
          note={pp.note}
          onSave={(note) => actions.patchOne.mutate({ paperId: paper.id, note })}
        />
      </div>
    </li>
  );
}

/** A short "why it matters" note: click to edit, Enter or blur saves, Esc cancels. */
function NoteField({ title, note, onSave }: { title: string; note: string; onSave: (note: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(note);
  const start = () => {
    setDraft(note);
    setEditing(true);
  };
  const commit = () => {
    setEditing(false);
    const v = draft.trim();
    if (v !== note) onSave(v);
  };

  if (editing) {
    return (
      <textarea
        className="proj-note-input"
        autoFocus
        rows={2}
        maxLength={2000}
        value={draft}
        aria-label={`Note for ${title}`}
        placeholder="Why it matters to this project (Enter saves, Shift+Enter for a new line, Esc cancels)"
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            commit();
          } else if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            setEditing(false);
          }
        }}
      />
    );
  }
  return note ? (
    <button type="button" className="proj-note" onClick={start} title="Edit note">
      <span className="sr-only">Edit note: </span>
      {note}
    </button>
  ) : (
    <button type="button" className="link-btn proj-note-add" onClick={start}>
      + note
    </button>
  );
}
