import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api/client";
import { qk, storeProject, useProjects, useZotero } from "../../api/queries";
import type { Project, ProjectZoteroLink, ZoteroCollection, ZoteroStatus } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, SkeletonLines } from "../../components/ui";

/** Collections in tree order with "Parent / Child" labels. */
function collectionOptions(cols: ZoteroCollection[]): { col: ZoteroCollection; path: string }[] {
  const byParent = new Map<string | null, ZoteroCollection[]>();
  const keys = new Set(cols.map((c) => c.key));
  for (const c of cols) {
    const parent = c.parent_key && keys.has(c.parent_key) ? c.parent_key : null;
    byParent.set(parent, [...(byParent.get(parent) ?? []), c]);
  }
  const out: { col: ZoteroCollection; path: string }[] = [];
  const walk = (parent: string | null, prefix: string, depth: number) => {
    const kids = (byParent.get(parent) ?? []).sort((a, b) => a.name.localeCompare(b.name));
    for (const c of kids) {
      const path = prefix ? `${prefix} / ${c.name}` : c.name;
      out.push({ col: c, path });
      if (depth < 20) walk(c.key, path, depth + 1);
    }
  };
  walk(null, "", 0);
  return out;
}

export function zoteroCollectionUrl(z: ZoteroStatus, key: string): string | null {
  return z.username ? `https://www.zotero.org/${encodeURIComponent(z.username)}/collections/${encodeURIComponent(key)}` : null;
}

/** Link the project to a Zotero collection (existing or new), or unlink it. */
export function ZoteroPanel({ p }: { p: Project }) {
  const qc = useQueryClient();
  const toast = useToast();
  const z = useZotero();
  const linked = p.zotero_collection;

  const unlink = useMutation({
    mutationFn: () => api.unlinkProjectZotero(p.id),
    onSuccess: (project) => {
      storeProject(qc, project);
      qc.invalidateQueries({ queryKey: qk.zoteroCollections });
      toast.success("Unlinked from Zotero (the collection stays in Zotero)");
    },
    onError: (err) => toast.error(`Couldn't unlink: ${err.message}`),
  });

  let body;
  if (z.isLoading) body = <SkeletonLines lines={2} />;
  else if (z.isError) body = <ErrorBox error={z.error} onRetry={() => z.refetch()} />;
  else if (!z.data?.connected) {
    body = (
      <p className="muted small side-note">
        Zotero isn't connected. <Link to="/settings#zotero">Connect it in Settings</Link> to keep this project's
        citations in a Zotero collection.
      </p>
    );
  } else if (linked) {
    const url = zoteroCollectionUrl(z.data, linked.key);
    body = (
      <>
        <p className="small side-note">
          Linked to{" "}
          {url ? (
            <a href={url} target="_blank" rel="noopener noreferrer">
              {linked.name}
            </a>
          ) : (
            <strong>{linked.name}</strong>
          )}
          .
        </p>
        <p className="muted small">
          {z.data.can_write
            ? "Papers you cite here are added to the collection, and items you add to it in Zotero become citations here."
            : "Items in the collection sync here as citations. The key is read-only, so new citations aren't pushed to Zotero."}
        </p>
        <div className="card-actions">
          <button
            type="button"
            className="btn btn-sm btn-ghost btn-danger"
            disabled={unlink.isPending}
            onClick={() => window.confirm(`Unlink “${linked.name}”? The collection and its items stay in Zotero.`) && unlink.mutate()}
          >
            {unlink.isPending ? <Spinner /> : null} Unlink collection
          </button>
        </div>
      </>
    );
  } else {
    body = <LinkCollection p={p} z={z.data} />;
  }

  return (
    <section className="card side-card" id="zotero" aria-labelledby="zot-h">
      <h2 id="zot-h" className="side-title">
        <Icon name="zotero" size={16} /> Zotero
      </h2>
      {body}
    </section>
  );
}

function LinkCollection({ p, z }: { p: Project; z: ZoteroStatus }) {
  const qc = useQueryClient();
  const toast = useToast();
  const projects = useProjects();
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const cols = useQuery({ queryKey: qk.zoteroCollections, queryFn: api.zoteroCollections, staleTime: 60_000 });
  const options = useMemo(() => collectionOptions(cols.data ?? []), [cols.data]);
  const projectName = (id: number) => projects.data?.find((x) => x.id === id)?.name ?? `project ${id}`;

  const link = useMutation({
    mutationFn: (req: ProjectZoteroLink) => api.linkProjectZotero(p.id, req),
    onSuccess: (project) => {
      storeProject(qc, project);
      qc.invalidateQueries({ queryKey: qk.zoteroCollections });
      qc.invalidateQueries({ queryKey: qk.zotero });
      setError(null);
      toast.success(`Linked to Zotero collection “${project.zotero_collection?.name ?? ""}”`);
    },
    onError: (err) => setError(err.message),
  });

  return (
    <div className="zot-link">
      <p className="muted small side-note">Keep this project in step with a Zotero collection.</p>
      {cols.isLoading ? (
        <SkeletonLines lines={1} />
      ) : cols.isError ? (
        <ErrorBox error={cols.error} onRetry={() => cols.refetch()} />
      ) : options.length === 0 ? (
        <p className="muted small">No collections in your Zotero library yet.</p>
      ) : (
        <div className="zot-pick">
          <select aria-label="Zotero collection" value={key} onChange={(e) => setKey(e.target.value)}>
            <option value="">Choose a collection…</option>
            {options.map(({ col, path }) => {
              const taken = col.project_id != null && col.project_id !== p.id;
              return (
                <option key={col.key} value={col.key} disabled={taken}>
                  {path} ({col.item_count}){taken ? ` — linked to ${projectName(col.project_id!)}` : ""}
                </option>
              );
            })}
          </select>
        </div>
      )}
      <div className="card-actions">
        {options.length > 0 && !cols.isLoading && !cols.isError && (
          <button
            type="button"
            className="btn btn-sm"
            disabled={!key || link.isPending}
            onClick={() => link.mutate({ collection_key: key })}
          >
            {link.isPending && link.variables?.collection_key ? <Spinner /> : <Icon name="link" />} Link
          </button>
        )}
        <button
          type="button"
          className="btn btn-sm"
          disabled={!z.can_write || link.isPending}
          onClick={() => link.mutate({ create: true })}
          title={z.can_write ? undefined : "Needs a Zotero key with write access"}
        >
          {link.isPending && link.variables?.create ? <Spinner /> : <Icon name="plus" />} Create “{p.name}”
        </button>
      </div>
      {!z.can_write && (
        <p className="muted small">Creating a collection needs a key with write access (Settings → Zotero).</p>
      )}
      {error && (
        <p className="error-text small" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
