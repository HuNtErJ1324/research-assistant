import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, isNotFound } from "../../api/client";
import { qk, useProject } from "../../api/queries";
import type { Project, ProjectPatch, ProjectStatus } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { Markdown } from "../../components/Markdown";
import { ConflictNotice, RefetchNotice, SaveIndicator } from "../../components/SyncState";
import { useToast } from "../../components/Toast";
import { EmptyState, ErrorBox, Segmented, SkeletonCards, Switch } from "../../components/ui";
import { useAutosave } from "../../hooks/useAutosave";
import { fmtDate, pluralize, PROJECT_STATUS_LABEL, relTime } from "../../lib/format";
import { DocumentsSection } from "./Documents";
import { PapersSection } from "./Papers";
import { SuggestionsSection } from "./AddPapers";
import { ExportCard, ReposCard } from "./Side";
import { ZoteroPanel } from "./Zotero";

const STATUSES: ProjectStatus[] = ["active", "paused", "archived"];

function BackLink() {
  return (
    <Link to="/projects" className="back-link">
      <Icon name="left" /> Projects
    </Link>
  );
}

export function ProjectPage() {
  const { id } = useParams<{ id: string }>();
  const pid = id && /^\d+$/.test(id) ? Number(id) : null;
  const project = useProject(pid);

  if (pid == null || (project.isError && isNotFound(project.error) && !project.data)) {
    return (
      <div className="page page-wide">
        <BackLink />
        <EmptyState icon="alert" title="Project not found">
          <p>It may have been deleted.</p>
          <Link to="/projects" className="btn">
            All projects
          </Link>
        </EmptyState>
      </div>
    );
  }
  if (project.isLoading) {
    return (
      <div className="page page-wide" aria-busy="true">
        <BackLink />
        <div className="skeleton-line skeleton-title" />
        <SkeletonCards count={3} />
      </div>
    );
  }
  if (!project.data) {
    if (!project.isError) return null;
    return (
      <div className="page page-wide">
        <BackLink />
        <ErrorBox error={project.error} onRetry={() => project.refetch()} />
      </div>
    );
  }
  // A failed background refetch keeps the project (and an unsaved description) on screen.
  const notice = project.isError ? (
    <RefetchNotice
      what="this project"
      error={project.error}
      updatedAt={project.dataUpdatedAt}
      fetching={project.isFetching}
      onRetry={() => void project.refetch()}
    />
  ) : null;
  return <ProjectView key={pid} p={project.data} notice={notice} />;
}

/**
 * PATCH the project with an optimistic update. On error only the fields this mutation changed go
 * back (a full snapshot would also undo a description autosave or another edit made meanwhile).
 */
export function usePatchProject(id: number) {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: (p: ProjectPatch) => api.patchProject(id, p),
    onMutate: async (p) => {
      await qc.cancelQueries({ queryKey: qk.project(id) });
      const fields: Partial<Project> = Object.fromEntries(
        Object.entries(p).filter(([, v]) => v !== undefined && v !== null),
      );
      const cached = qc.getQueryData<Project>(qk.project(id));
      const prev: Partial<Project> = cached
        ? Object.fromEntries(Object.keys(fields).map((k) => [k, cached[k as keyof Project]]))
        : {};
      qc.setQueryData<Project>(qk.project(id), (old) => (old ? { ...old, ...fields } : old));
      return { fields, prev };
    },
    onError: (err, _p, ctx) => {
      if (ctx) {
        // Restore a field only while it still shows this mutation's value (no later edit replaced it).
        qc.setQueryData<Project>(qk.project(id), (old) => {
          if (!old) return old;
          const back = Object.fromEntries(
            Object.entries(ctx.prev).filter(([k]) => old[k as keyof Project] === ctx.fields[k as keyof Project]),
          );
          return { ...old, ...back };
        });
        qc.invalidateQueries({ queryKey: qk.project(id) });
      }
      toast.error(`Couldn't update the project: ${err.message}`);
    },
    onSuccess: (project) => {
      qc.setQueryData(qk.project(id), project);
      qc.invalidateQueries({ queryKey: qk.projects });
      qc.invalidateQueries({ queryKey: qk.projectSuggestions(id) });
    },
  });
}

function ProjectView({ p, notice }: { p: Project; notice: ReactNode }) {
  return (
    <div className="page page-wide project-page">
      <BackLink />
      {notice}
      <ProjectHeader p={p} />
      <div className="proj-layout">
        <div className="proj-main">
          <DescriptionEditor p={p} />
          <PapersSection p={p} />
          <DocumentsSection p={p} />
          <SuggestionsSection p={p} />
        </div>
        <aside className="proj-side" aria-label="Export, repositories and Zotero">
          <ExportCard p={p} />
          <ReposCard p={p} />
          <ZoteroPanel p={p} />
        </aside>
      </div>
      <DeleteProject p={p} />
    </div>
  );
}

function ProjectHeader({ p }: { p: Project }) {
  const patch = usePatchProject(p.id);
  const [renaming, setRenaming] = useState(false);
  const related = Math.max(0, p.paper_count - p.cite_count);

  return (
    <header className="proj-head">
      <p className="eyebrow">Project · {PROJECT_STATUS_LABEL[p.status].toLowerCase()}</p>
      {renaming ? (
        <RenameInput
          value={p.name}
          onDone={(name) => {
            setRenaming(false);
            if (name && name !== p.name) patch.mutate({ name });
          }}
        />
      ) : (
        <div className="proj-title-row">
          <h1 className="page-title proj-title">{p.name}</h1>
          <button type="button" className="icon-btn" aria-label="Rename project" title="Rename" onClick={() => setRenaming(true)}>
            <Icon name="edit" />
          </button>
        </div>
      )}
      <div className="meta">
        <span>{pluralize(p.cite_count, "citation")}</span>
        <span>{related} related</span>
        <span>{pluralize(p.repo_count, "repo")}</span>
        <span title={fmtDate(p.created_at)}>created {relTime(p.created_at)}</span>
      </div>
      <div className="card proj-controls">
        <div className="control">
          <span className="control-label">Status</span>
          <Segmented
            label="Project status"
            size="sm"
            value={p.status}
            options={STATUSES.map((s) => ({ value: s, label: PROJECT_STATUS_LABEL[s] }))}
            onChange={(status) => patch.mutate({ status })}
          />
        </div>
        <Switch
          checked={p.use_in_brief}
          onChange={(use_in_brief) => patch.mutate({ use_in_brief })}
          label="Use in the daily brief"
          description={
            p.status === "active"
              ? "Its description, repositories and papers steer what the brief picks."
              : "Only active projects steer the brief."
          }
        />
      </div>
    </header>
  );
}

function RenameInput({ value, onDone }: { value: string; onDone: (name: string | null) => void }) {
  const [draft, setDraft] = useState(value);
  const done = useRef(false);
  const finish = (name: string | null) => {
    if (done.current) return;
    done.current = true;
    onDone(name);
  };
  return (
    <input
      className="proj-name-input"
      aria-label="Project name"
      autoFocus
      maxLength={120}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onFocus={(e) => e.currentTarget.select()}
      onBlur={() => finish(draft.trim() || null)}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          finish(draft.trim() || null);
        } else if (e.key === "Escape") {
          e.preventDefault();
          finish(null);
        }
      }}
    />
  );
}

/**
 * Markdown description with Write/Preview and a 1 s debounced autosave (hooks/useAutosave.ts): flushed
 * on blur, on leaving the page and when the page is hidden; newer text from another device is picked
 * up, and a clash with unsaved text here is shown instead of being overwritten.
 */
function DescriptionEditor({ p }: { p: Project }) {
  const qc = useQueryClient();
  const toast = useToast();
  const id = p.id;
  const desc = useAutosave({
    key: `project-description:${id}`,
    serverValue: p.description,
    delayMs: 1000,
    normalize: (v) => v.trim(), // the server stores the description trimmed
    save: async (value, keepalive) => {
      const updated = await api.patchProject(id, { description: value }, keepalive);
      qc.setQueryData<Project>(qk.project(id), (old) =>
        old ? { ...old, description: updated.description, updated_at: updated.updated_at } : old,
      );
      qc.invalidateQueries({ queryKey: qk.projects });
      qc.invalidateQueries({ queryKey: qk.projectSuggestions(id) });
      return updated.description;
    },
    onError: (err) => toast.error(`Description not saved (kept on this device): ${err.message}`),
    onStale: () => void qc.invalidateQueries({ queryKey: qk.project(id) }),
  });
  const text = desc.text;
  const [mode, setMode] = useState<"edit" | "preview">(text.trim() ? "preview" : "edit");

  return (
    <section className="paper-section proj-desc" aria-labelledby="desc-h">
      <div className="section-head">
        <h2 id="desc-h" className="section-title">
          Description
        </h2>
        <span aria-live="polite">
          <SaveIndicator state={desc.state} onRetry={desc.flush} />
        </span>
        <Segmented
          label="Description view"
          size="sm"
          value={mode}
          options={[
            { value: "edit", label: "Write" },
            { value: "preview", label: "Preview" },
          ]}
          onChange={setMode}
        />
      </div>
      {desc.conflict !== null && (
        <ConflictNotice
          what="This description"
          theirs={desc.conflict}
          fromDraft={desc.conflictFromDraft}
          onKeepMine={desc.keepMine}
          onLoadTheirs={desc.loadTheirs}
        />
      )}
      {mode === "edit" ? (
        <textarea
          className="notes-input"
          aria-label="Project description (markdown)"
          placeholder="Goal, research questions, current angle — markdown and $math$ supported. The brief and the suggestions use this."
          value={text}
          rows={Math.min(20, Math.max(5, text.split("\n").length + 2))}
          onChange={(e) => desc.change(e.target.value)}
          onBlur={desc.flush}
        />
      ) : text.trim() ? (
        <div className="notes-preview" onDoubleClick={() => setMode("edit")}>
          <Markdown>{text}</Markdown>
        </div>
      ) : (
        <p className="muted">
          No description yet.{" "}
          <button type="button" className="link-btn" onClick={() => setMode("edit")}>
            Write one
          </button>{" "}
          — it steers the brief and the suggestions below.
        </p>
      )}
    </section>
  );
}

function DeleteProject({ p }: { p: Project }) {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  const del = useMutation({
    mutationFn: () => api.deleteProject(p.id),
    onSuccess: () => {
      qc.removeQueries({ queryKey: qk.project(p.id) });
      qc.invalidateQueries({ queryKey: qk.projects });
      qc.invalidateQueries({ queryKey: ["paper"] });
      toast.success(`Deleted ${p.name}`);
      navigate("/projects");
    },
    onError: (err) => toast.error(`Couldn't delete: ${err.message}`),
  });
  const zotero = p.zotero_collection ? ` The Zotero collection “${p.zotero_collection.name}” is not touched.` : "";
  return (
    <div className="danger-zone">
      <button
        type="button"
        className="btn btn-ghost btn-sm btn-danger"
        disabled={del.isPending}
        onClick={() => {
          if (window.confirm(`Delete the project “${p.name}”? Its papers stay in your library.${zotero}`)) del.mutate();
        }}
      >
        {del.isPending ? <Spinner /> : <Icon name="trash" />} Delete project
      </button>
    </div>
  );
}
