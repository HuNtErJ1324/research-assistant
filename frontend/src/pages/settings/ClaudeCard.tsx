import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { ClaudeStatus, SystemStatus } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { SkeletonLines } from "../../components/ui";

const PILL: Record<ClaudeStatus["state"], [string, string]> = {
  ready: ["pill-ok", "Signed in"],
  signed_out: ["pill-err", "Not signed in"],
  no_connector: ["pill-err", "alphaXiv not reachable"],
  missing: ["pill-err", "Not installed"],
};

/**
 * Settings → Connections → Claude: alphaXiv, the brief and the AI answers all run through the server's
 * Claude Code login. Says what is missing and how to fix it (Docker or native), with a re-check.
 */
export function ClaudeCard({ status }: { status?: SystemStatus }) {
  const qc = useQueryClient();
  const toast = useToast();
  const check = useMutation({
    mutationFn: api.checkClaude,
    onSuccess: (c) => {
      qc.invalidateQueries({ queryKey: qk.status });
      if (c.state === "ready") toast.success("Claude is signed in");
      else if (c.job_id != null) toast.success("Testing the alphaXiv connector with a sync…");
      else toast.error(c.detail ?? "Claude still isn't ready");
    },
    onError: (err) => toast.error(`Couldn't check Claude: ${err.message}`),
  });
  const c = status?.claude;
  const docker = !!status?.in_container;
  const run = docker ? "docker compose exec -it research-assist claude" : "claude";

  return (
    <div className="card connection-card">
      <div className="connection-head">
        <Icon name="sparkle" size={22} />
        <h3>Claude</h3>
        {c && <span className={`pill ${PILL[c.state][0]}`}>{PILL[c.state][1]}</span>}
      </div>
      {!c ? (
        <SkeletonLines lines={2} />
      ) : c.state === "ready" ? (
        <p className="muted small">
          alphaXiv sync, Discover, AI overviews, “Ask this paper” and the daily brief run through this server's Claude
          Code login, on your Claude plan.
        </p>
      ) : (
        <>
          <p className="small">
            {c.state === "missing"
              ? "The claude CLI isn't installed on this server, so alphaXiv sync, Discover, AI answers and the AI brief are off. Everything else works."
              : c.state === "signed_out"
                ? "Claude Code is installed but not signed in, so alphaXiv sync, Discover, AI answers and the AI brief are off. Everything else works."
                : "Claude is signed in, but the last alphaXiv call couldn't use the alphaXiv connector."}
          </p>
          <ol className="steps small">
            {c.state === "missing" && (
              <li>
                Install <a href="https://claude.com/claude-code" target="_blank" rel="noreferrer">Claude Code</a> on the
                server (or set <code>RA_CLAUDE_BIN</code>), then restart Research Assist.
              </li>
            )}
            {c.state !== "no_connector" && (
              <li>
                Sign in once: run <code>{run}</code> {docker ? "on the computer running Docker" : "on the server"}, type{" "}
                <code>/login</code> and follow the link to sign in with your Claude account.
              </li>
            )}
            <li>
              On <a href="https://claude.ai/settings/connectors" target="_blank" rel="noreferrer">claude.ai → Settings → Connectors</a>,
              enable the alphaXiv connector (and Google Drive, for Drive sources).
            </li>
            <li>Check again. Your alphaXiv library syncs as soon as Claude is ready.</li>
          </ol>
          {c.state === "no_connector" && c.detail && <p className="error-text small">{c.detail}</p>}
        </>
      )}
      {c && c.state !== "ready" && c.state !== "missing" && (
        <div className="card-actions">
          <button type="button" className="btn btn-sm btn-primary" onClick={() => check.mutate()} disabled={check.isPending}>
            {check.isPending ? <Spinner /> : <Icon name="refresh" />} Check again
          </button>
        </div>
      )}
    </div>
  );
}
