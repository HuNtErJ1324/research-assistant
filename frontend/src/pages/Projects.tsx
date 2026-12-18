import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import { qk, useProjects } from "../api/queries";
import type { ProjectStatus, ProjectSummary } from "../api/types";
import { Icon, Spinner } from "../components/Icon";
import { useToast } from "../components/Toast";
import { ChipsInput, EmptyState, ErrorBox, SkeletonCards } from "../components/ui";
import { fmtDate, parseRepo, plainText, pluralize, PROJECT_STATUS_LABEL, relTime } from "../lib/format";

const GROUPS: ProjectStatus[] = ["active", "paused", "archived"];

export function ProjectsPage() {
  const projects = useProjects();
  const [params, setParams] = useSearchParams();
  const showNew = params.get("new") === "1";
  const setShowNew = (v: boolean) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (v) next.set("new", "1");
        else next.delete("new");
        return next;
      },
      { replace: true },
    );

  const list = projects.data ?? [];

  return (
    <div className="page page-wide">
      <header className="page-head">
        <div>
          <h1 className="page-title">Projects</h1>
          <p className="muted">Research efforts with their repositories, papers and a running BibTeX library.</p>
        </div>
        <div className="page-actions">
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => setShowNew(!showNew)}
            aria-expanded={showNew}
          >
            <Icon name="plus" /> New project
          </button>
        </div>
      </header>

      {showNew && <NewProjectForm onClose={() => setShowNew(false)} />}

      {projects.isLoading ? (
        <SkeletonCards count={3} />
      ) : projects.isError ? (
        <ErrorBox error={projects.error} onRetry={() => projects.refetch()} />
      ) : list.length === 0 ? (
        !showNew && (
          <EmptyState icon="projects" title="No projects yet">
            <p>
              A project gathers the papers you cite (or read) for one piece of work, links its GitHub repositories, and
              keeps a .bib file up to date. Active projects also steer the daily brief.
            </p>
            <button type="button" className="btn btn-primary" onClick={() => setShowNew(true)}>
              <Icon name="plus" /> Create your first project
            </button>
          </EmptyState>
        )
      ) : (
        GROUPS.map((status) => {
          const items = list.filter((p) => p.status === status);
          if (!items.length) return null;
          const grid = (
            <div className="proj-grid">
              {items.map((p) => (
                <ProjectCard key={p.id} p={p} />
              ))}
            </div>
          );
          return status === "archived" ? (
            <details key={status} className="proj-group-archived">
              <summary className="section-title">
                Archived <span className="count">{items.length}</span>
              </summary>
              {grid}
            </details>
          ) : (
            <section key={status} aria-labelledby={`pg-${status}`}>
              <h2 id={`pg-${status}`} className="section-title">
                {PROJECT_STATUS_LABEL[status]} <span className="count">{items.length}</span>
              </h2>
              {grid}
            </section>
          );
        })
      )}
    </div>
  );
}

function ProjectCard({ p }: { p: ProjectSummary }) {
  const desc = plainText(p.description);
  const related = Math.max(0, p.paper_count - p.cite_count);
  return (
    <article className={`card proj-card status-${p.status}`}>
      <h3 className="proj-card-title">
        <Link to={`/projects/${p.id}`}>{p.name}</Link>
      </h3>
      {desc ? <p className="proj-card-desc clamp-3">{desc}</p> : <p className="proj-card-desc muted">No description.</p>}
      <div className="meta">
        <span>{pluralize(p.cite_count, "citation")}</span>
        {related > 0 && <span>{related} related</span>}
        <span>{pluralize(p.repo_count, "repo")}</span>
        {p.zotero_collection && (
          <span title={`Zotero collection: ${p.zotero_collection.name}`}>
            <Icon name="zotero" size={13} /> {p.zotero_collection.name}
          </span>
        )}
      </div>
      <div className="meta proj-card-foot">
        {p.status === "active" &&
          (p.use_in_brief ? (
            <span className="pill pill-ok" title="Steers the daily brief">
              in brief
            </span>
          ) : (
            <span className="pill" title="Not used by the daily brief">
              not in brief
            </span>
          ))}
        <span title={`Created ${fmtDate(p.created_at)}`}>updated {relTime(p.updated_at)}</span>
      </div>
    </article>
  );
}

function NewProjectForm({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [repos, setRepos] = useState<string[]>([]);
  const badRepos = repos.filter((r) => !parseRepo(r));

  const create = useMutation({
    mutationFn: () => api.createProject({ name: name.trim(), description: description.trim(), repos }),
    onSuccess: (p) => {
      qc.setQueryData(qk.project(p.id), p);
      qc.invalidateQueries({ queryKey: qk.projects });
      toast.success(`Created ${p.name}`);
      navigate(`/projects/${p.id}`);
    },
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (name.trim() && !badRepos.length && !create.isPending) create.mutate();
  };

  return (
    <form className="card proj-new" onSubmit={submit} aria-label="New project">
      <label className="field">
        <span>Name</span>
        <input
          autoFocus
          required
          maxLength={120}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. Few-step sampling for diffusion models"
        />
      </label>
      <label className="field">
        <span>Description — goal, research questions, current angle (markdown)</span>
        <textarea
          rows={4}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="What is this project trying to find out? The brief uses this to pick papers."
        />
      </label>
      <div className="field">
        <span>GitHub repositories</span>
        <ChipsInput
          label="GitHub repositories"
          value={repos}
          onChange={setRepos}
          placeholder="owner/repo or a github.com URL — Enter to add"
          normalize={(s) => parseRepo(s) ?? s.trim()}
        />
        {badRepos.length > 0 && (
          <p className="error-text small" role="alert">
            Not a GitHub repository: {badRepos.join(", ")}. Use owner/repo or a github.com link.
          </p>
        )}
      </div>
      {create.isError && <ErrorBox error={create.error} />}
      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={!name.trim() || badRepos.length > 0 || create.isPending}>
          {create.isPending ? <Spinner /> : <Icon name="plus" />} Create project
        </button>
        <button type="button" className="btn btn-ghost" onClick={onClose}>
          Cancel
        </button>
      </div>
    </form>
  );
}
