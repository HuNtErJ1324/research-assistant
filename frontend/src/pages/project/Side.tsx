import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api, projectBibtexPath } from "../../api/client";
import { storeProject, useStatus } from "../../api/queries";
import type { Project, ProjectRepo } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { Markdown } from "../../components/Markdown";
import { useToast } from "../../components/Toast";
import { Segmented } from "../../components/ui";
import { copyText, saveTextFile } from "../../lib/files";
import { parseRepo, relTime } from "../../lib/format";

type Scope = "cite" | "all";

/** Download / copy the project's .bib (GET /api/projects/{id}/bibtex). */
export function ExportCard({ p }: { p: Project }) {
  const toast = useToast();
  const [scope, setScope] = useState<Scope>("cite");
  const [busy, setBusy] = useState<"download" | "copy" | null>(null);
  const role = scope === "cite" ? ("cite" as const) : undefined;
  const count = scope === "cite" ? p.cite_count : p.paper_count;

  const fetchBib = async (what: "download" | "copy") => {
    setBusy(what);
    try {
      const file = await api.projectBibtex(p.id, role);
      if (what === "download") {
        saveTextFile(file.filename ?? `${p.slug}.bib`, file.text, "text/x-bibtex;charset=utf-8");
      } else if (await copyText(file.text)) {
        toast.success(`Copied ${count} BibTeX ${count === 1 ? "entry" : "entries"}`);
      } else {
        toast.error("Couldn't copy — your browser blocked clipboard access. Use Download instead.");
      }
    } catch (err) {
      toast.error(`Couldn't export BibTeX: ${(err as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const copyUrl = async () => {
    const url = new URL(projectBibtexPath(p.id, role), window.location.origin).toString();
    if (await copyText(url)) toast.info("Link copied — it always serves the current .bib");
    else toast.error("Couldn't copy the link.");
  };

  return (
    <section className="card side-card" aria-labelledby="bib-h">
      <h2 id="bib-h" className="side-title">
        <Icon name="download" size={16} /> BibTeX export
      </h2>
      <Segmented<Scope>
        label="Entries to export"
        size="sm"
        value={scope}
        onChange={setScope}
        options={[
          { value: "cite", label: `Citations (${p.cite_count})` },
          { value: "all", label: `All (${p.paper_count})` },
        ]}
      />
      <p className="muted small side-note">
        <code>{p.slug}.bib</code> — entries sorted by cite key; missing ones are generated on the fly.
      </p>
      <div className="card-actions">
        <button type="button" className="btn btn-sm btn-primary" disabled={busy !== null} onClick={() => void fetchBib("download")}>
          {busy === "download" ? <Spinner /> : <Icon name="download" />} Download .bib
        </button>
        <button type="button" className="btn btn-sm" disabled={busy !== null} onClick={() => void fetchBib("copy")}>
          {busy === "copy" ? <Spinner /> : <Icon name="copy" />} Copy
        </button>
        <button type="button" className="btn btn-sm btn-ghost" onClick={() => void copyUrl()} title="A stable URL for this project's .bib">
          <Icon name="link" /> Link
        </button>
      </div>
    </section>
  );
}

/** Linked GitHub repositories: add by owner/repo or URL, remove, show what GitHub refresh knows. */
export function ReposCard({ p }: { p: Project }) {
  const qc = useQueryClient();
  const toast = useToast();
  const status = useStatus();
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const ghConnected = status.data?.github_connected;

  const add = useMutation({
    mutationFn: (repo: string) => api.addProjectRepo(p.id, repo),
    onSuccess: (project) => {
      storeProject(qc, project);
      setText("");
      setError(null);
    },
    onError: (err) => setError(err.message),
  });
  const remove = useMutation({
    mutationFn: (fullName: string) => api.removeProjectRepo(p.id, fullName),
    onSuccess: (project) => storeProject(qc, project),
    onError: (err) => toast.error(`Couldn't remove the repository: ${err.message}`),
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const repo = parseRepo(text);
    if (!repo) {
      setError("Use owner/repo or a github.com link.");
      return;
    }
    if (p.repos.some((r) => r.full_name.toLowerCase() === repo.toLowerCase())) {
      setError(`${repo} is already linked.`);
      return;
    }
    add.mutate(repo);
  };

  return (
    <section className="card side-card" aria-labelledby="repos-h">
      <h2 id="repos-h" className="side-title">
        <Icon name="github" size={16} /> Repositories <span className="count">{p.repos.length}</span>
      </h2>
      {status.data && !ghConnected && (
        <p className="muted small side-note">
          GitHub isn't connected, so repositories aren't checked or summarised.{" "}
          <Link to="/settings#connections">Connect GitHub</Link>
        </p>
      )}
      {p.repos.length === 0 ? (
        <p className="muted small side-note">No repositories linked. Their activity tells the brief what you're building.</p>
      ) : (
        <ul className="repo-list">
          {p.repos.map((r) => (
            <RepoItem
              key={r.full_name}
              r={r}
              busy={remove.isPending && remove.variables === r.full_name}
              onRemove={() => remove.mutate(r.full_name)}
            />
          ))}
        </ul>
      )}
      <form className="repo-add" onSubmit={submit}>
        <input
          aria-label="Add a repository (owner/repo or GitHub URL)"
          placeholder="owner/repo or URL"
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          value={text}
          aria-invalid={!!error}
          onChange={(e) => {
            setText(e.target.value);
            if (error) setError(null);
          }}
        />
        <button type="submit" className="btn btn-sm" disabled={!text.trim() || add.isPending}>
          {add.isPending ? <Spinner /> : <Icon name="plus" />} Add
        </button>
      </form>
      {error && (
        <p className="error-text small" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}

function RepoItem({ r, busy, onRemove }: { r: ProjectRepo; busy: boolean; onRemove: () => void }) {
  const text = r.summary ?? r.description;
  return (
    <li className="repo">
      <div className="repo-head">
        <a href={r.html_url} target="_blank" rel="noopener noreferrer" className="repo-name">
          {r.full_name}
        </a>
        {r.private && <span className="pill">private</span>}
        {r.language && <span className="muted small">{r.language}</span>}
        <span className="spacer" />
        <button
          type="button"
          className="icon-btn"
          aria-label={`Unlink ${r.full_name}`}
          title="Unlink repository"
          disabled={busy}
          onClick={onRemove}
        >
          {busy ? <Spinner size={14} /> : <Icon name="x" />}
        </button>
      </div>
      {text && <Markdown className="small repo-summary">{text}</Markdown>}
      <div className="meta">
        {r.last_activity_at && <span>active {relTime(r.last_activity_at)}</span>}
        {!r.tracked && <span title="Fetched with the next GitHub refresh">no activity fetched yet</span>}
      </div>
    </li>
  );
}
