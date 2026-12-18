import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import { qk, useRemoveFromProject } from "../../api/queries";
import type { PaperDetail, PaperProjectRef, ProjectRole } from "../../api/types";
import { AddToProjectMenu } from "../../components/AddToProject";
import { Icon } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ROLE_LABEL } from "../../lib/format";

const other = (r: ProjectRole): ProjectRole => (r === "cite" ? "related" : "cite");

/** The paper's research projects as chips (role toggles on click), plus "Add to project". */
export function PaperProjects({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const remove = useRemoveFromProject();
  const key = qk.paper(paper.id);

  const setRefs = (fn: (refs: PaperProjectRef[]) => PaperProjectRef[]) =>
    qc.setQueryData<PaperDetail>(key, (old) => (old ? { ...old, projects: fn(old.projects) } : old));

  const setRole = useMutation({
    mutationFn: ({ projectId, role }: { projectId: number; role: ProjectRole }) =>
      api.patchProjectPaper(projectId, paper.id, { role }),
    onMutate: async ({ projectId, role }) => {
      await qc.cancelQueries({ queryKey: key });
      const prev = qc.getQueryData<PaperDetail>(key);
      setRefs((refs) => refs.map((r) => (r.id === projectId ? { ...r, role } : r)));
      return { prev };
    },
    onError: (err, _v, ctx) => {
      if (ctx?.prev) qc.setQueryData(key, ctx.prev);
      toast.error(`Couldn't change the role: ${err.message}`);
    },
    onSuccess: (_pp, { projectId }) => {
      qc.invalidateQueries({ queryKey: qk.project(projectId) });
      qc.invalidateQueries({ queryKey: qk.projects });
    },
  });

  const onRemove = (ref: PaperProjectRef) => {
    const prev = qc.getQueryData<PaperDetail>(key);
    setRefs((refs) => refs.filter((r) => r.id !== ref.id));
    remove.mutate(
      { projectId: ref.id, paperId: paper.id },
      {
        onSuccess: () => toast.success(`Removed from ${ref.name}`),
        onError: () => prev && qc.setQueryData(key, prev),
      },
    );
  };

  return (
    <section className="paper-section" aria-labelledby="pp-h">
      <div className="section-head">
        <h2 id="pp-h" className="section-title">
          <Icon name="projects" size={16} /> Projects
        </h2>
        <div className="section-actions">
          <AddToProjectMenu paperIds={[paper.id]} exclude={paper.projects.map((r) => r.id)} />
        </div>
      </div>
      {paper.projects.length === 0 ? (
        <p className="muted small">Not in any project yet.</p>
      ) : (
        <ul className="proj-chips">
          {paper.projects.map((r) => (
            <li key={r.id} className={`proj-chip role-${r.role}`}>
              <Link to={`/projects/${r.id}`} className="proj-chip-name">
                {r.name}
              </Link>
              <button
                type="button"
                className="proj-chip-role"
                title={`Role: ${ROLE_LABEL[r.role]} — click to make it ${ROLE_LABEL[other(r.role)].toLowerCase()}`}
                aria-label={`Role in ${r.name}: ${ROLE_LABEL[r.role]}. Switch to ${ROLE_LABEL[other(r.role)]}`}
                onClick={() => setRole.mutate({ projectId: r.id, role: other(r.role) })}
              >
                {ROLE_LABEL[r.role]}
              </button>
              <button type="button" className="proj-chip-x" aria-label={`Remove from ${r.name}`} title="Remove from project" onClick={() => onRemove(r)}>
                <Icon name="x" size={12} />
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
