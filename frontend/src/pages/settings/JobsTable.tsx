import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useState } from "react";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { Job, JobKind } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, SkeletonLines } from "../../components/ui";
import { fmtDateTime, jobDuration, jobLabel, relTime } from "../../lib/format";
import { useNow } from "../../lib/hooks";

const RUNNABLE: JobKind[] = [
  "alphaxiv_sync",
  "alphaxiv_outbox",
  "enrich",
  "embed",
  "github_refresh",
  "interests_suggest",
  "brief",
  "maintenance",
  "zotero_sync",
  "zotero_push",
  "bibtex_fill",
  "fulltext",
  "passages_embed",
  "alphaxiv_notes_sync",
  "sources_sync",
];

function JobStatusPill({ status }: { status: Job["status"] }) {
  return (
    <span className={`pill job-${status}`}>
      {status === "running" && <Spinner size={10} />}
      {status}
    </span>
  );
}

function pretty(value: unknown): string {
  try {
    const s = JSON.stringify(value, null, 2);
    return s.length > 4000 ? `${s.slice(0, 4000)}\n…` : s;
  } catch {
    return String(value);
  }
}

export function JobsTable() {
  const qc = useQueryClient();
  const toast = useToast();
  const [open, setOpen] = useState<number | null>(null);
  const [kind, setKind] = useState<JobKind | "">("");
  useNow(15_000);
  const jobs = useQuery({
    queryKey: qk.jobs,
    queryFn: () => api.jobs({ limit: 40 }),
    refetchInterval: 5000,
  });
  const run = useMutation({
    mutationFn: (k: JobKind) => api.runJob(k),
    onSuccess: (j) => {
      toast.success(`Started: ${jobLabel(j.kind)}`);
      setKind("");
      qc.invalidateQueries({ queryKey: qk.jobs });
      qc.invalidateQueries({ queryKey: qk.status });
    },
    onError: (err) => toast.error(`Couldn't start job: ${err.message}`),
  });

  return (
    <div>
      <div className="run-job">
        <select aria-label="Job to run" value={kind} onChange={(e) => setKind(e.target.value as JobKind | "")}>
          <option value="">Run a job…</option>
          {RUNNABLE.map((k) => (
            <option key={k} value={k}>
              {jobLabel(k)}
            </option>
          ))}
        </select>
        <button type="button" className="btn btn-sm" disabled={!kind || run.isPending} onClick={() => kind && run.mutate(kind)}>
          {run.isPending ? <Spinner /> : <Icon name="right" />} Run
        </button>
      </div>

      {jobs.isLoading ? (
        <SkeletonLines lines={5} />
      ) : jobs.isError ? (
        <ErrorBox error={jobs.error} onRetry={() => jobs.refetch()} />
      ) : !jobs.data?.length ? (
        <p className="muted">No jobs have run yet.</p>
      ) : (
        <div className="table-wrap">
          <table className="jobs-table">
            <thead>
              <tr>
                <th scope="col">Job</th>
                <th scope="col">Status</th>
                <th scope="col" className="col-progress">
                  Progress
                </th>
                <th scope="col">When</th>
                <th scope="col" className="col-dur">
                  Took
                </th>
              </tr>
            </thead>
            <tbody>
              {jobs.data.map((j) => {
                const expanded = open === j.id;
                return (
                  <Fragment key={j.id}>
                    <tr className={expanded ? "expanded" : ""}>
                      <td>
                        <button
                          type="button"
                          className="link-btn job-toggle"
                          aria-expanded={expanded}
                          onClick={() => setOpen(expanded ? null : j.id)}
                        >
                          <Icon name={expanded ? "chevronDown" : "right"} size={14} />
                          {jobLabel(j.kind)}
                        </button>
                        <span className="muted small"> #{j.id} · {j.trigger}</span>
                      </td>
                      <td>
                        <JobStatusPill status={j.status} />
                      </td>
                      <td className="col-progress">
                        <span className={j.status === "failed" ? "error-text" : "muted"}>
                          {j.status === "failed" ? j.error : j.progress}
                        </span>
                      </td>
                      <td title={fmtDateTime(j.created_at)}>{relTime(j.created_at)}</td>
                      <td className="col-dur tabular">{jobDuration(j.started_at, j.finished_at)}</td>
                    </tr>
                    {expanded && (
                      <tr className="job-detail">
                        <td colSpan={5}>
                          {j.status === "failed" && j.error && <p className="error-text small">{j.error}</p>}
                          {j.progress && j.status !== "failed" && <p className="small">{j.progress}</p>}
                          {Object.keys(j.args ?? {}).length > 0 && (
                            <p className="small">
                              <strong>Args</strong> <code>{JSON.stringify(j.args)}</code>
                            </p>
                          )}
                          <pre className="log">{j.log || "(no log output)"}</pre>
                          {j.result != null && (
                            <details>
                              <summary className="small">Result</summary>
                              <pre className="log">{pretty(j.result)}</pre>
                            </details>
                          )}
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
