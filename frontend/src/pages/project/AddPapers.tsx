import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { api } from "../../api/client";
import { qk, useAddToProject, useSettings } from "../../api/queries";
import type { ImportResult, PaperStatus, Project, ProjectRole, SearchHit } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { PaperLink } from "../../components/PaperNav";
import { useToast } from "../../components/Toast";
import { ErrorBox, Segmented, SkeletonLines, StatusPill, Switch } from "../../components/ui";
import { authorsShort, pluralize, STATUS_LABEL, STATUS_MENU, yearOf } from "../../lib/format";
import { useDebounced, useElapsed } from "../../lib/hooks";

type Mode = "search" | "paste";

const SUGGESTIONS_SHOWN = 5;

const ROLE_OPTIONS: { value: ProjectRole; label: string; title: string }[] = [
  { value: "cite", label: "Citations", title: "Go into the bibliography (.bib export)" },
  { value: "related", label: "Related", title: "Relevant reading, not cited" },
];

const PASTE_PLACEHOLDER = `One per line — any mix of:
2501.12948
https://arxiv.org/abs/2402.03300
https://doi.org/10.1145/3292500.3330701
Attention Is All You Need
…or paste a whole .bib file (non-arXiv entries are kept as imported).`;

export function AddPapersPanel({ p, onClose }: { p: Project; onClose: () => void }) {
  const [mode, setMode] = useState<Mode>("search");
  const [role, setRole] = useState<ProjectRole>("cite");
  return (
    <div className="card proj-add" role="region" aria-label="Add papers">
      <div className="proj-add-head">
        <Segmented<Mode>
          label="How to add papers"
          size="sm"
          value={mode}
          onChange={setMode}
          options={[
            { value: "search", label: "Search library" },
            { value: "paste", label: "Paste / BibTeX" },
          ]}
        />
        <span className="proj-add-role">
          <span className="control-label">as</span>
          <Segmented label="Add as" size="sm" value={role} options={ROLE_OPTIONS} onChange={setRole} />
        </span>
        <button type="button" className="icon-btn proj-add-close" aria-label="Close add papers" onClick={onClose}>
          <Icon name="x" />
        </button>
      </div>
      {mode === "search" ? <LibraryPicker p={p} role={role} /> : <PasteImport p={p} role={role} />}
    </div>
  );
}

/** Search the library (GET /api/papers?q=) and add the checked papers. */
function LibraryPicker({ p, role }: { p: Project; role: ProjectRole }) {
  const toast = useToast();
  const add = useAddToProject();
  const [q, setQ] = useState("");
  const dq = useDebounced(q.trim(), 250);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const inProject = new Set(p.papers.map((x) => x.paper.id));

  const results = useQuery({
    queryKey: ["paper-picker", dq],
    queryFn: ({ signal }) =>
      api.papers({ q: dq || undefined, status: "all", sort: dq ? "relevance" : "added", order: "desc", limit: 30 }, signal),
    placeholderData: (prev) => prev,
    staleTime: 15_000,
  });
  const items = results.data?.items ?? [];

  const toggle = (id: string) =>
    setPicked((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  const submit = () => {
    const ids = [...picked].filter((id) => !inProject.has(id));
    if (!ids.length) return;
    add.mutate(
      { projectId: p.id, paperIds: ids, role, quiet: true },
      {
        onSuccess: () => {
          setPicked(new Set());
          toast.success(`Added ${pluralize(ids.length, "paper")} as ${role === "cite" ? "citations" : "related reading"}`);
        },
      },
    );
  };

  return (
    <div className="picker">
      <div className="search-input">
        <Icon name="search" />
        <input
          type="search"
          autoFocus
          aria-label="Search your library"
          placeholder="Search titles, authors, abstracts…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape" && q) {
              e.preventDefault();
              setQ("");
            }
          }}
        />
        {results.isFetching && <Spinner size={14} label="Searching" />}
      </div>
      {results.isError ? (
        <ErrorBox error={results.error} onRetry={() => results.refetch()} />
      ) : results.isLoading ? (
        <SkeletonLines lines={4} />
      ) : items.length === 0 ? (
        <p className="muted small picker-empty">{dq ? "No library papers match." : "Your library is empty — paste references instead."}</p>
      ) : (
        <>
          <p className="muted small picker-caption" aria-live="polite">
            {dq ? `${results.data?.total ?? items.length} matches` : "Recently added"}
            {(results.data?.total ?? 0) > items.length && ` · showing ${items.length}`}
          </p>
          <ul className={`picker-list${results.isPlaceholderData ? " is-stale" : ""}`}>
            {items.map((hit) => (
              <PickerRow
                key={hit.id}
                hit={hit}
                inProject={inProject.has(hit.id)}
                checked={picked.has(hit.id)}
                onToggle={() => toggle(hit.id)}
              />
            ))}
          </ul>
        </>
      )}
      <div className="form-actions picker-actions">
        <button type="button" className="btn btn-primary btn-sm" disabled={!picked.size || add.isPending} onClick={submit}>
          {add.isPending ? <Spinner /> : <Icon name="plus" />} Add {picked.size ? pluralize(picked.size, "paper") : "papers"}
        </button>
        {picked.size > 0 && (
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setPicked(new Set())}>
            Clear selection
          </button>
        )}
      </div>
    </div>
  );
}

function PickerRow({ hit, inProject, checked, onToggle }: { hit: SearchHit; inProject: boolean; checked: boolean; onToggle: () => void }) {
  const year = yearOf(hit.published_date);
  return (
    <li className={`picker-row${inProject ? " in-project" : ""}`}>
      <label className="picker-label">
        <input type="checkbox" checked={checked || inProject} disabled={inProject} onChange={onToggle} />
        <span className="picker-main">
          <span className="picker-title">{hit.title}</span>
          <span className="muted small">
            {[authorsShort(hit.authors, 2), hit.venue, year].filter(Boolean).join(" · ")}
          </span>
        </span>
      </label>
      {inProject ? <span className="pill">in project</span> : <StatusPill status={hit.status} />}
    </li>
  );
}

/** Paste ids / URLs / titles / BibTeX → POST /api/projects/{id}/import. */
function PasteImport({ p, role }: { p: Project; role: ProjectRole }) {
  const qc = useQueryClient();
  const toast = useToast();
  const settings = useSettings();
  const [text, setText] = useState("");
  const [status, setStatus] = useState<PaperStatus>("done");
  const [push, setPush] = useState(false);
  const [result, setResult] = useState<ImportResult | null>(null);
  const twoWay = settings.data?.alphaxiv_two_way_sync ?? false;

  const run = useMutation({
    mutationFn: () => api.importToProject(p.id, { text, role, status, push_to_alphaxiv: push && twoWay }),
    onSuccess: (r) => {
      setResult(r);
      const attached = r.added.length + r.existing.length;
      qc.invalidateQueries({ queryKey: qk.project(p.id) });
      qc.invalidateQueries({ queryKey: qk.projects });
      qc.invalidateQueries({ queryKey: qk.projectSuggestions(p.id) });
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: qk.status });
      if (attached) setText("");
      toast.success(
        `Attached ${pluralize(attached, "paper")} (${r.added.length} new to the library)${r.unresolved.length ? `, ${r.unresolved.length} unresolved` : ""}`,
      );
    },
  });
  const elapsed = useElapsed(run.isPending);
  const lines = text.split("\n").filter((l) => l.trim()).length;
  const isBib = /@\w+\s*[{(]/.test(text);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (text.trim() && !run.isPending) run.mutate();
  };

  return (
    <form className="paste-import" onSubmit={submit}>
      <label className="field">
        <span>References</span>
        <textarea
          className="mono"
          rows={8}
          spellCheck={false}
          value={text}
          placeholder={PASTE_PLACEHOLDER}
          onChange={(e) => setText(e.target.value)}
        />
      </label>
      <div className="form-row">
        <label className="field">
          <span>Reading status for papers new to the library</span>
          <select value={status} onChange={(e) => setStatus(e.target.value as PaperStatus)}>
            {STATUS_MENU.filter((s) => s !== "inbox").map((s) => (
              <option key={s} value={s}>
                {STATUS_LABEL[s]}
              </option>
            ))}
          </select>
        </label>
      </div>
      <Switch
        checked={push && twoWay}
        disabled={!twoWay}
        onChange={setPush}
        label="Also save new arXiv papers to alphaXiv"
        description={twoWay ? "Off by default: citations don't need to be in your reading folders." : "Two-way sync is off in Settings."}
      />
      <div className="form-actions">
        <button type="submit" className="btn btn-primary btn-sm" disabled={!text.trim() || run.isPending}>
          {run.isPending ? <Spinner /> : <Icon name="import" />}{" "}
          {isBib ? "Import BibTeX" : `Import ${lines > 0 ? pluralize(lines, "line") : ""}`}
        </button>
        {run.isPending && (
          <span className="muted small" role="status">
            Resolving references… {elapsed}s (arXiv and DBLP lookups are rate-limited)
          </span>
        )}
      </div>
      {run.isError && <ErrorBox error={run.error} onRetry={() => run.mutate()} />}
      {result && <ImportSummary r={result} />}
    </form>
  );
}

function ImportSummary({ r }: { r: ImportResult }) {
  const attached = [...r.added, ...r.existing];
  return (
    <div className="import-summary" role="status">
      <p className="small">
        <Icon name="check" size={14} /> Attached {pluralize(attached.length, "paper")}: {r.added.length} new to the
        library, {r.existing.length} already there.
        {r.unresolved.length > 0 && <span className="error-text"> {r.unresolved.length} unresolved.</span>}
      </p>
      {attached.length > 0 && (
        <details>
          <summary className="small">Show attached papers</summary>
          <ul className="compact-list">
            {attached.map((x) => (
              <li key={x.id}>
                <PaperLink id={x.id} className="paper-title-sm">
                  {x.title}
                </PaperLink>
                <span className="muted small">{authorsShort(x.authors, 2)}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
      {r.unresolved.length > 0 && (
        <ul className="unresolved">
          {r.unresolved.map((u, i) => (
            <li key={i}>
              <code>{u.line}</code>
              <span className="muted small">{u.reason}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Library papers most similar to the project (GET /api/projects/{id}/suggestions), one-click add. */
export function SuggestionsSection({ p }: { p: Project }) {
  const add = useAddToProject();
  const [added, setAdded] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  const sugg = useQuery({
    queryKey: qk.projectSuggestions(p.id),
    queryFn: () => api.projectSuggestions(p.id, 10),
    staleTime: 5 * 60_000,
  });
  const inProject = new Set(p.papers.map((x) => x.paper.id));
  const items = (sugg.data ?? []).filter((h) => !added.has(h.id) && !inProject.has(h.id));
  const shown = showAll ? items : items.slice(0, SUGGESTIONS_SHOWN);

  const addOne = (id: string, role: ProjectRole) => {
    setAdded((s) => new Set(s).add(id));
    add.mutate(
      { projectId: p.id, paperIds: [id], role, quiet: true },
      {
        onError: () =>
          setAdded((s) => {
            const n = new Set(s);
            n.delete(id);
            return n;
          }),
      },
    );
  };

  return (
    <section className="paper-section" aria-labelledby="sugg-h">
      <div className="section-head">
        <h2 id="sugg-h" className="section-title">
          <Icon name="sparkle" size={16} /> Suggestions
        </h2>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={() => {
            setAdded(new Set());
            void sugg.refetch();
          }}
          disabled={sugg.isFetching}
        >
          {sugg.isFetching ? <Spinner /> : <Icon name="refresh" />} Refresh
        </button>
      </div>
      <p className="muted small">From your library: papers closest to this project's description, repositories and papers.</p>
      {sugg.isLoading ? (
        <SkeletonLines lines={4} />
      ) : sugg.isError ? (
        <ErrorBox error={sugg.error} onRetry={() => sugg.refetch()} />
      ) : items.length === 0 ? (
        <p className="muted">
          {sugg.data?.length
            ? "You've gone through all of these — refresh for more."
            : "Nothing to suggest yet. Add a description or a few papers so there's something to compare against."}
        </p>
      ) : (
        <>
          <ul className="compact-list sugg-list">
            {shown.map((h) => (
              <li key={h.id}>
                <div className="sugg-main">
                  <PaperLink id={h.id} className="paper-title-sm">
                    {h.title}
                  </PaperLink>
                  <span className="muted small">
                    {[authorsShort(h.authors, 2), h.venue, yearOf(h.published_date)].filter(Boolean).join(" · ")}
                  </span>
                </div>
                <div className="sugg-actions">
                  <button type="button" className="btn btn-sm" onClick={() => addOne(h.id, "cite")} aria-label={`Cite ${h.title}`}>
                    <Icon name="plus" /> Cite
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => addOne(h.id, "related")}
                    aria-label={`Add ${h.title} as related`}
                  >
                    Related
                  </button>
                </div>
              </li>
            ))}
          </ul>
          {items.length > shown.length && (
            <button type="button" className="link-btn small sugg-more" onClick={() => setShowAll(true)}>
              Show {items.length - shown.length} more
            </button>
          )}
        </>
      )}
    </section>
  );
}
