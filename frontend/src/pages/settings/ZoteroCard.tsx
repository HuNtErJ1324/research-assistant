import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { api } from "../../api/client";
import { qk, useJobRunner, useZotero } from "../../api/queries";
import type { ZoteroStatus } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, JobProgress, Segmented, SkeletonLines } from "../../components/ui";
import { fmtDateTime, relTime, STATUS_LABEL } from "../../lib/format";

const NEW_KEY_URL = "https://www.zotero.org/settings/keys/new";

/** Settings → Connections → Zotero: connect with an API key, sync, push, disconnect. */
export function ZoteroCard() {
  const qc = useQueryClient();
  const toast = useToast();
  const z = useZotero();
  const invalidate = [qk.zotero, qk.zoteroCollections, ["papers"], ["paper"], qk.projects, ["project"], qk.tags];
  const sync = useJobRunner("zotero_sync", { invalidate, successMessage: "Zotero library synced" });
  const push = useJobRunner("zotero_push", { invalidate: [qk.zotero, ["project"]], successMessage: "Pending changes pushed to Zotero" });

  const setStatus = (s: ZoteroStatus) => {
    qc.setQueryData(qk.zotero, s);
    qc.invalidateQueries({ queryKey: qk.status });
    qc.invalidateQueries({ queryKey: qk.projects });
    qc.invalidateQueries({ queryKey: ["project"] });
  };

  const disconnect = useMutation({
    mutationFn: api.zoteroDisconnect,
    onSuccess: (s) => {
      setStatus(s);
      qc.removeQueries({ queryKey: qk.zoteroCollections });
      toast.success("Zotero disconnected");
    },
    onError: (err) => toast.error(`Couldn't disconnect: ${err.message}`),
  });

  const s = z.data;
  return (
    <div className="card connection-card" id="zotero">
      <div className="connection-head">
        <Icon name="zotero" size={22} />
        <h3>Zotero</h3>
        {s && (
          <span className={`pill ${s.connected ? (s.last_sync_status === "failed" ? "pill-err" : "pill-ok") : ""}`}>
            {s.connected ? (s.last_sync_status === "failed" ? "Last sync failed" : (s.username ?? "Connected")) : "Not connected"}
          </span>
        )}
      </div>
      <p className="muted small">
        Zotero stays your citation manager: its library is imported here, and each project can mirror a Zotero
        collection so new citations land in Zotero (and in your Word / LaTeX tools) too.
      </p>

      {z.isLoading ? (
        <SkeletonLines lines={3} />
      ) : z.isError ? (
        <ErrorBox error={z.error} onRetry={() => z.refetch()} />
      ) : !s ? null : s.connected ? (
        <>
          <dl className="stats">
            <div>
              <dt>Account</dt>
              <dd className="stat-text">{s.username ?? s.user_id ?? "—"}</dd>
            </div>
            <div>
              <dt>Last sync</dt>
              <dd title={fmtDateTime(s.last_sync_at)}>{relTime(s.last_sync_at)}</dd>
            </div>
            <div>
              <dt>Items</dt>
              <dd>{s.item_count}</dd>
            </div>
            <div>
              <dt>Collections</dt>
              <dd>{s.collection_count}</dd>
            </div>
            <div>
              <dt>Write access</dt>
              <dd className={s.can_write ? "" : "muted"}>{s.can_write ? "Yes" : "No"}</dd>
            </div>
            <div>
              <dt>Pending pushes</dt>
              <dd>{s.pending_push}</dd>
            </div>
            <div>
              <dt>Failed pushes</dt>
              <dd className={s.failed_push ? "error-text" : ""}>{s.failed_push}</dd>
            </div>
          </dl>
          {s.last_error && (
            <p className="error-text small" role="alert">
              {s.last_sync_status === "failed" ? "Last sync failed: " : ""}
              {s.last_error}
            </p>
          )}
          {!s.can_write && (
            <p className="muted small">
              This key is read-only, so citations you add to projects aren't pushed to Zotero. To enable that,{" "}
              <a href={NEW_KEY_URL} target="_blank" rel="noopener noreferrer">
                create a key
              </a>{" "}
              with write access, disconnect and connect again.
            </p>
          )}
          <p className="muted small">New items from Zotero arrive as “{STATUS_LABEL[s.default_status]}”.</p>
          {sync.running && <JobProgress job={sync.job} label="Sync" />}
          {push.running && <JobProgress job={push.job} label="Push" />}
          <div className="card-actions">
            <button type="button" className="btn btn-sm btn-primary" onClick={sync.start} disabled={sync.running}>
              {sync.running ? <Spinner /> : <Icon name="refresh" />} Sync now
            </button>
            {s.can_write && s.pending_push + s.failed_push > 0 && (
              <button type="button" className="btn btn-sm" onClick={push.start} disabled={push.running}>
                {push.running ? <Spinner /> : null} {s.failed_push ? "Retry pushes" : "Push pending changes"}
              </button>
            )}
            <button
              type="button"
              className="btn btn-sm btn-ghost btn-danger"
              disabled={disconnect.isPending}
              onClick={() =>
                window.confirm(
                  "Disconnect Zotero? The API key and the item mapping are forgotten here. Papers stay in your library and nothing is deleted in Zotero.",
                ) && disconnect.mutate()
              }
            >
              Disconnect
            </button>
          </div>
        </>
      ) : (
        <ConnectForm onConnected={setStatus} />
      )}
    </div>
  );
}

function ConnectForm({ onConnected }: { onConnected: (s: ZoteroStatus) => void }) {
  const toast = useToast();
  const [key, setKey] = useState("");
  const [defaultStatus, setDefaultStatus] = useState<"to_read" | "done">("to_read");
  const connect = useMutation({
    mutationFn: () => api.zoteroConnect({ api_key: key.trim(), default_status: defaultStatus }),
    onSuccess: (s) => {
      setKey("");
      onConnected(s);
      toast.success(`Connected to Zotero${s.username ? ` as ${s.username}` : ""} — importing your library`);
    },
  });
  const tooShort = key.trim().length > 0 && key.trim().length < 10;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (key.trim().length >= 10 && !connect.isPending) connect.mutate();
  };

  return (
    <form className="zotero-connect" onSubmit={submit} autoComplete="off">
      <ol className="steps small">
        <li>
          <a href={NEW_KEY_URL} target="_blank" rel="noopener noreferrer">
            Create a Zotero API key
          </a>{" "}
          (zotero.org → Settings → Security → Applications).
        </li>
        <li>
          Under <em>Personal Library</em>, tick <strong>Allow library access</strong> — needed to import your library.
        </li>
        <li>
          Also tick <strong>Allow write access</strong> if citations you add to a project should be added to its Zotero
          collection. Research Assist never deletes anything in Zotero.
        </li>
        <li>Paste the key below.</li>
      </ol>
      <div className="pat-form">
        <label className="field grow">
          <span>Zotero API key</span>
          <input
            type="password"
            name="zotero-api-key"
            autoComplete="off"
            spellCheck={false}
            value={key}
            onChange={(e) => setKey(e.target.value)}
            placeholder="paste the key"
            aria-invalid={tooShort}
          />
        </label>
      </div>
      <div className="field">
        <span>New items from Zotero arrive as</span>
        <Segmented<"to_read" | "done">
          label="Status for imported items"
          size="sm"
          value={defaultStatus}
          onChange={setDefaultStatus}
          options={[
            { value: "to_read", label: STATUS_LABEL.to_read },
            { value: "done", label: STATUS_LABEL.done },
          ]}
        />
      </div>
      <p className="muted small">
        Items tagged to-read / unread or read / done in Zotero use that instead. The key is stored on this server only and
        never shown again.
      </p>
      {connect.isError && <ErrorBox error={connect.error} />}
      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={key.trim().length < 10 || connect.isPending}>
          {connect.isPending ? <Spinner /> : <Icon name="link" />} Connect Zotero
        </button>
        {connect.isPending && <span className="muted small">Checking the key with Zotero…</span>}
      </div>
    </form>
  );
}
