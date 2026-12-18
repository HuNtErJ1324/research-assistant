import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import {
  invalidateForJob,
  qk,
  useClaudeBlocked,
  useFullTextStatus,
  useJobRunner,
  usePollJob,
  useProjects,
  useSettings,
  useSources,
} from "../../api/queries";
import type { DocSource, DocSourceCreate, DocSourceKind, DocSourcePatch } from "../../api/types";
import { ConnectClaude } from "../../components/ConnectClaude";
import { SOURCE_KIND_ICON } from "../../components/DocBits";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, JobProgress, Segmented, SkeletonLines } from "../../components/ui";
import {
  driveRefOk,
  fmtDateTime,
  gitUrlOk,
  isGithub,
  isOverleaf,
  pluralize,
  relTime,
  SOURCE_KIND_LABEL,
} from "../../lib/format";

/** Settings → Sources: Drive folders/files and git repositories, plus full-text indexing. */
export function SourcesSection() {
  return (
    <section id="sources" className="settings-section" aria-labelledby="h-sources">
      <h2 id="h-sources" className="section-title">
        Sources
      </h2>
      <p className="muted small sources-privacy">
        Only the Drive folders and files and the repositories you add here are read — never the rest of your Drive or
        GitHub.
      </p>
      <div className="stack">
        <SourcesCard />
        <FullTextCard />
      </div>
    </section>
  );
}

/** Keep the sources list in step after a change. */
function storeSource(qc: QueryClient, s: DocSource): void {
  qc.setQueryData<DocSource[]>(qk.sources, (old) => (old ? old.map((x) => (x.id === s.id ? s : x)) : old));
}

function SourcesCard() {
  const sources = useSources();
  const settings = useSettings();
  const [adding, setAdding] = useState<DocSourceKind | null>(null);
  const list = sources.data ?? [];
  const hours = settings.data?.sync_interval_hours;

  const toggle = (kind: DocSourceKind) => setAdding((k) => (k === kind ? null : kind));

  return (
    <div className="card connection-card">
      <div className="connection-head">
        <Icon name="note" size={22} />
        <h3>Documents</h3>
        {sources.data && <span className="pill">{pluralize(list.length, "source")}</span>}
      </div>
      <p className="muted small">
        Google Docs and files from Drive, and LaTeX, BibTeX and markdown files from git (Overleaf, GitHub) appear under{" "}
        <Link to="/notes">Notes</Link>, in search and for coding agents.
        {hours ? ` Enabled sources sync every ${pluralize(hours, "hour")}.` : ""}
      </p>

      {sources.isLoading ? (
        <SkeletonLines lines={3} />
      ) : sources.isError ? (
        <ErrorBox error={sources.error} onRetry={() => sources.refetch()} />
      ) : list.length === 0 ? (
        <p className="muted small sources-empty">No sources yet.</p>
      ) : (
        <ul className="source-list">
          {list.map((s) => (
            <SourceRow key={s.id} s={s} />
          ))}
        </ul>
      )}

      <div className="card-actions">
        <button type="button" className={`btn btn-sm${adding === "gdrive" ? " is-on" : ""}`} aria-expanded={adding === "gdrive"} onClick={() => toggle("gdrive")}>
          <Icon name="cloud" /> Add Google Drive folder or doc
        </button>
        <button type="button" className={`btn btn-sm${adding === "git" ? " is-on" : ""}`} aria-expanded={adding === "git"} onClick={() => toggle("git")}>
          <Icon name="git" /> Add git repository
        </button>
      </div>
      {adding && <AddSourceForm key={adding} initialKind={adding} onDone={() => setAdding(null)} />}
    </div>
  );
}

function statusPill(s: DocSource, syncing: boolean) {
  if (syncing) {
    return (
      <span className="pill">
        <Spinner size={10} /> Syncing
      </span>
    );
  }
  if (s.last_status === "failed") return <span className="pill pill-err">Last sync failed</span>;
  if (s.last_status === "succeeded") return <span className="pill pill-ok">Synced</span>;
  return <span className="pill">Not synced yet</span>;
}

function SourceRow({ s }: { s: DocSource }) {
  const qc = useQueryClient();
  const toast = useToast();
  const projects = useProjects();
  const [jobId, setJobId] = useState<number | null>(null);
  const [editingToken, setEditingToken] = useState(false);

  const patch = useMutation({
    mutationFn: (p: DocSourcePatch) => api.patchSource(s.id, p),
    onSuccess: (updated, p) => {
      storeSource(qc, updated);
      qc.invalidateQueries({ queryKey: qk.sources });
      if ("project_id" in p) {
        qc.invalidateQueries({ queryKey: ["project"] });
        qc.invalidateQueries({ queryKey: ["documents"] });
        toast.success(updated.project ? `“${updated.name}” now feeds ${updated.project.name}` : `“${updated.name}” is no longer in a project`);
      }
      if (p.enabled != null) {
        toast.success(updated.enabled ? `“${updated.name}” syncs automatically again` : `Paused automatic sync of “${updated.name}”`);
      }
    },
    onError: (err) => toast.error(`Couldn't update “${s.name}”: ${err.message}`),
  });

  const remove = useMutation({
    mutationFn: () => api.deleteSource(s.id),
    onSuccess: () => {
      qc.setQueryData<DocSource[]>(qk.sources, (old) => old?.filter((x) => x.id !== s.id));
      invalidateForJob(qc, "sources_sync"); // its documents are gone
      toast.success(`Removed “${s.name}” and its documents`);
    },
    onError: (err) => toast.error(`Couldn't remove “${s.name}”: ${err.message}`),
  });

  const sync = useMutation({
    mutationFn: () => api.syncSource(s.id),
    onSuccess: (job) => {
      setJobId(job.id);
      qc.setQueryData(qk.job(job.id), job);
      qc.invalidateQueries({ queryKey: qk.status });
    },
    onError: (err) => toast.error(`Couldn't start the sync: ${err.message}`),
  });
  const { job } = usePollJob(jobId, (j) => {
    setJobId(null);
    invalidateForJob(qc, "sources_sync");
    if (j.status === "succeeded") toast.success(`Synced “${s.name}”`);
    else toast.error(`Sync of “${s.name}” failed: ${j.error ?? "unknown error"}`);
  });
  const following = jobId != null && (!job || job.status === "queued" || job.status === "running");
  const syncing = sync.isPending || following || s.last_status === "running" || s.last_status === "queued";

  const branch = typeof s.options.branch === "string" ? s.options.branch : null;
  const isFolder = s.options.is_folder === true ? true : s.options.is_folder === false ? false : null;
  const kindText =
    s.kind === "gdrive" ? (isFolder === null ? SOURCE_KIND_LABEL.gdrive : isFolder ? "Drive folder" : "Drive file") : SOURCE_KIND_LABEL.git;
  const projectOptions = (projects.data ?? []).filter((p) => p.status !== "archived" || p.id === s.project?.id);

  const confirmRemove = () => {
    const where = s.kind === "git" ? "the repository" : "Google Drive";
    const docs = s.document_count ? `its ${pluralize(s.document_count, "document")}` : "its documents";
    if (window.confirm(`Remove “${s.name}”? ${docs[0].toUpperCase()}${docs.slice(1)} are deleted here; nothing changes in ${where}.`)) {
      remove.mutate();
    }
  };

  return (
    <li className={`source${s.enabled ? "" : " disabled"}`}>
      <div className="source-head">
        <Icon name={SOURCE_KIND_ICON[s.kind]} />
        {s.url ? (
          <a href={s.url} target="_blank" rel="noopener noreferrer" className="repo-name">
            {s.name}
          </a>
        ) : (
          <span className="repo-name">{s.name}</span>
        )}
        <span className="pill">{kindText}</span>
        {statusPill(s, syncing)}
        <span className="spacer" />
        <label className="inline-switch" title={s.enabled ? "Synced automatically" : "Paused: not synced automatically"}>
          <span className="small muted">{s.enabled ? "Auto-sync" : "Paused"}</span>
          <input
            type="checkbox"
            role="switch"
            className="switch"
            aria-label={`Sync “${s.name}” automatically`}
            checked={patch.isPending && patch.variables?.enabled != null ? patch.variables.enabled : s.enabled}
            disabled={patch.isPending}
            onChange={(e) => patch.mutate({ enabled: e.target.checked })}
          />
        </label>
      </div>
      <div className="meta">
        <Link to={`/notes?source=${s.id}`}>{pluralize(s.document_count, "document")}</Link>
        <span title={fmtDateTime(s.last_sync_at)}>synced {relTime(s.last_sync_at)}</span>
        {branch && (
          <span>
            branch <code>{branch}</code>
          </span>
        )}
        {s.kind === "git" && <span>{s.has_token ? "token stored" : isGithub(s.ref) ? "uses the server's gh login" : "no token"}</span>}
      </div>
      {s.last_error && s.last_status === "failed" && !syncing && (
        <p className="error-text small" role="alert">
          {s.last_error}
        </p>
      )}
      {following && <JobProgress job={job} label="Sync" />}
      <div className="source-actions">
        <label className="source-project">
          <span className="control-label">Project</span>
          <select
            aria-label={`Project of “${s.name}”`}
            value={patch.isPending && patch.variables && "project_id" in patch.variables ? (patch.variables.project_id ?? "") : (s.project?.id ?? "")}
            disabled={patch.isPending}
            onChange={(e) => patch.mutate({ project_id: e.target.value ? Number(e.target.value) : null })}
          >
            <option value="">No project</option>
            {s.project && !projectOptions.some((p) => p.id === s.project!.id) && <option value={s.project.id}>{s.project.name}</option>}
            {projectOptions.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <span className="spacer" />
        <button type="button" className="btn btn-sm" onClick={() => sync.mutate()} disabled={syncing}>
          {syncing ? <Spinner /> : <Icon name="refresh" />} Sync now
        </button>
        {s.kind === "git" && (
          <button type="button" className={`btn btn-sm btn-ghost${editingToken ? " is-on" : ""}`} aria-expanded={editingToken} onClick={() => setEditingToken((v) => !v)}>
            Token…
          </button>
        )}
        <button type="button" className="btn btn-sm btn-ghost btn-danger" onClick={confirmRemove} disabled={remove.isPending}>
          {remove.isPending ? <Spinner /> : <Icon name="trash" />} Remove
        </button>
      </div>
      {editingToken && (
        <TokenEditor
          s={s}
          busy={patch.isPending}
          onSave={(token) =>
            patch.mutate(
              { token },
              {
                onSuccess: () => {
                  setEditingToken(false);
                  toast.success(token ? "Token saved — sync to use it" : "Token removed");
                },
              },
            )
          }
        />
      )}
    </li>
  );
}

function TokenEditor({ s, busy, onSave }: { s: DocSource; busy: boolean; onSave: (token: string) => void }) {
  const [token, setToken] = useState("");
  return (
    <form
      className="source-token"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        if (token.trim()) onSave(token.trim());
      }}
    >
      <label className="field grow">
        <span>{s.has_token ? "Replace the access token" : "Access token"}</span>
        <input type="password" autoComplete="off" spellCheck={false} value={token} onChange={(e) => setToken(e.target.value)} placeholder="paste the token" />
      </label>
      <div className="form-actions">
        <button type="submit" className="btn btn-sm btn-primary" disabled={!token.trim() || busy}>
          {busy ? <Spinner /> : null} Save token
        </button>
        {s.has_token && (
          <button type="button" className="btn btn-sm btn-ghost btn-danger" disabled={busy} onClick={() => onSave("")}>
            Remove stored token
          </button>
        )}
      </div>
      <p className="muted small">{TOKEN_HELP}</p>
    </form>
  );
}

const TOKEN_HELP =
  "Overleaf: Account settings → Git integration → create a token. GitHub repositories the server's gh login can read need no token. Tokens are stored on the server only and never shown again.";

/**
 * Add a Drive folder/file or a git repository (POST /api/sources, which starts the first sync).
 * Used in Settings → Sources and on a project page (with the project preset).
 */
export function AddSourceForm({
  initialKind = "gdrive",
  projectId = null,
  onDone,
}: {
  initialKind?: DocSourceKind;
  projectId?: number | null;
  onDone: () => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const projects = useProjects();
  const [kind, setKind] = useState<DocSourceKind>(initialKind);
  const [ref, setRef] = useState("");
  const [name, setName] = useState("");
  const [branch, setBranch] = useState("");
  const [token, setToken] = useState("");
  const [project, setProject] = useState<string>(projectId != null ? String(projectId) : "");
  const [touched, setTouched] = useState(false);
  // Drive is read through the server's agent harness: adding a Drive source can only fail while it can't run.
  const claudeBlocked = useClaudeBlocked();
  const driveBlocked = kind === "gdrive" ? claudeBlocked : null;

  const create = useMutation({
    mutationFn: (req: DocSourceCreate) => api.createSource(req),
    onSuccess: (s) => {
      qc.setQueryData<DocSource[]>(qk.sources, (old) => (old ? [...old.filter((x) => x.id !== s.id), s] : old));
      qc.invalidateQueries({ queryKey: qk.sources });
      qc.invalidateQueries({ queryKey: qk.status });
      if (s.project) qc.invalidateQueries({ queryKey: qk.project(s.project.id) });
      toast.success(`Added “${s.name}” — syncing now`);
      onDone();
    },
  });

  const value = ref.trim();
  const valid = kind === "gdrive" ? driveRefOk(value) : gitUrlOk(value);
  const overleafNoToken = kind === "git" && isOverleaf(value) && !token.trim();
  const showError = touched && !!value && !valid;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    setTouched(true);
    if (!valid || create.isPending || driveBlocked) return;
    create.mutate({
      kind,
      ref: value,
      name: name.trim() || null,
      project_id: project ? Number(project) : null,
      ...(kind === "git" ? { branch: branch.trim() || null, token: token.trim() || null } : {}),
    });
  };

  const projectOptions = (projects.data ?? []).filter((p) => p.status !== "archived" || String(p.id) === project);

  return (
    <form className="source-form" onSubmit={submit} autoComplete="off" aria-label="Add a document source">
      <Segmented<DocSourceKind>
        label="Kind of source"
        size="sm"
        value={kind}
        onChange={(k) => {
          setKind(k);
          setTouched(false);
          create.reset();
        }}
        options={[
          { value: "gdrive", label: "Google Drive" },
          { value: "git", label: "Git repository" },
        ]}
      />
      {kind === "gdrive" ? (
        <>
          <label className="field">
            <span>Link to a Drive folder, or to one Doc / file</span>
            <input
              autoFocus
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              value={ref}
              aria-invalid={showError}
              onChange={(e) => setRef(e.target.value)}
              onBlur={() => setTouched(true)}
              placeholder="https://drive.google.com/drive/folders/…"
            />
          </label>
          <p className="muted small">
            A folder brings in its Docs, Slides, Sheets, PDFs, Word and text files (subfolders included); a link to one
            Doc brings in just that. Read through the server's agent harness and its Google Drive connector.
          </p>
          {driveBlocked && <ConnectClaude state={driveBlocked} what="Google Drive is read" />}
        </>
      ) : (
        <>
          <label className="field">
            <span>Repository URL</span>
            <input
              autoFocus
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              value={ref}
              aria-invalid={showError}
              onChange={(e) => setRef(e.target.value)}
              onBlur={() => setTouched(true)}
              placeholder="https://git.overleaf.com/… or https://github.com/owner/repo"
            />
          </label>
          <div className="form-row">
            <label className="field grow">
              <span>Branch (optional)</span>
              <input spellCheck={false} autoCapitalize="off" value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="default branch" />
            </label>
            <label className="field grow">
              <span>Access token (optional)</span>
              <input
                type="password"
                name="source-token"
                autoComplete="off"
                spellCheck={false}
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder={isGithub(value) ? "not needed for GitHub" : "Overleaf git token"}
              />
            </label>
          </div>
          <p className={`small ${overleafNoToken ? "warn-text" : "muted"}`}>
            {overleafNoToken ? "Overleaf needs a token. " : ""}
            {TOKEN_HELP} Files pulled: <code>*.tex</code>, <code>*.bib</code>, <code>*.md</code>, <code>*.txt</code>.
          </p>
        </>
      )}
      {showError && (
        <p className="error-text small" role="alert">
          {kind === "gdrive"
            ? "That doesn't look like a Google Drive or Docs link."
            : "Use an https:// clone URL (or git@host:path)."}
        </p>
      )}
      <div className="form-row">
        <label className="field grow">
          <span>Name (optional)</span>
          <input value={name} maxLength={200} onChange={(e) => setName(e.target.value)} placeholder={kind === "git" ? "the repository's name" : "the folder's or file's name"} />
        </label>
        <label className="field grow">
          <span>Project</span>
          <select value={project} onChange={(e) => setProject(e.target.value)}>
            <option value="">No project</option>
            {projectOptions.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      {create.isError && <ErrorBox error={create.error} />}
      <div className="form-actions">
        <button type="submit" className="btn btn-primary btn-sm" disabled={!value || create.isPending || !!driveBlocked}>
          {create.isPending ? <Spinner /> : <Icon name="plus" />} Add and sync
        </button>
        <button type="button" className="btn btn-ghost btn-sm" onClick={onDone}>
          Cancel
        </button>
      </div>
    </form>
  );
}

/** Full-text indexing of library papers (GET /api/fulltext) and the `fulltext` job. */
function FullTextCard() {
  const run = useJobRunner("fulltext", {
    invalidate: [qk.fulltext, ["paper"], ["paper-text"]],
    successMessage: "Full texts fetched",
  });
  const st = useFullTextStatus(run.running);
  const s = st.data;

  return (
    <div className="card connection-card" id="fulltext-status">
      <div className="connection-head">
        <Icon name="pdf" size={22} />
        <h3>Full text</h3>
        {s && (
          <span className={`pill ${s.eligible > 0 && s.pending === 0 && s.failed === 0 ? "pill-ok" : ""}`}>
            {s.ready} of {s.eligible} indexed
          </span>
        )}
      </div>
      <p className="muted small">
        The PDF of each paper in your library (from arXiv, else the one stored in Zotero) is fetched, split into passages
        and indexed, so search finds text inside papers. PDFs aren't kept.
      </p>
      {st.isLoading ? (
        <SkeletonLines lines={2} />
      ) : st.isError ? (
        <ErrorBox error={st.error} onRetry={() => st.refetch()} />
      ) : s ? (
        <dl className="stats">
          <div>
            <dt>Ready</dt>
            <dd>
              {s.ready}
              <span className="stat-of"> / {s.eligible}</span>
            </dd>
          </div>
          <div>
            <dt>Pending</dt>
            <dd>{s.pending}</dd>
          </div>
          <div>
            <dt>Failed</dt>
            <dd className={s.failed ? "error-text" : ""}>{s.failed}</dd>
          </div>
          <div>
            <dt>No PDF</dt>
            <dd>{s.unavailable}</dd>
          </div>
          <div>
            <dt>Passages embedded</dt>
            <dd>
              {s.embedded}
              <span className="stat-of"> / {s.chunks}</span>
            </dd>
          </div>
        </dl>
      ) : null}
      {run.running && <JobProgress job={run.job} label="Full text" />}
      <div className="card-actions">
        <button type="button" className="btn btn-sm btn-primary" onClick={run.start} disabled={run.running}>
          {run.running ? <Spinner /> : <Icon name="download" />} Fetch missing full texts
        </button>
        {s && s.failed > 0 && <span className="muted small">Failed papers are retried up to three times.</span>}
      </div>
      {s && s.sample_due > 0 && !run.running && (
        <p className="muted small">
          {s.sample_due === 1 ? "1 sample paper is" : `${s.sample_due} sample papers are`} not fetched on schedule:
          their PDFs are downloaded only when you ask, with Fetch missing full texts or Fetch now on a paper.
        </p>
      )}
    </div>
  );
}
