import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";
import { api } from "../../api/client";
import { qk, useJobRunner } from "../../api/queries";
import type { AppSettings, GithubDeviceStart, GithubProject, GithubStatus, SettingsPatch } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { Markdown } from "../../components/Markdown";
import { useToast } from "../../components/Toast";
import { ErrorBox, JobProgress, SkeletonLines, Switch } from "../../components/ui";
import { relTime } from "../../lib/format";
import { NumberInput, Row } from "./fields";

const MODE_LABEL: Record<string, string> = {
  gh_cli: "via the server's gh CLI",
  pat: "via a personal access token",
  oauth: "via GitHub sign-in",
};

export function GithubCard({ settings, onSettings }: { settings?: AppSettings; onSettings: (p: SettingsPatch) => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [device, setDevice] = useState<(GithubDeviceStart & { startedAt: number }) | null>(null);

  const gh = useQuery({
    queryKey: qk.github,
    queryFn: api.github,
    refetchInterval: device ? Math.max(device.interval, 3) * 1000 : false,
  });
  const refresh = useJobRunner("github_refresh", { invalidate: [qk.github], successMessage: "GitHub activity refreshed" });

  const setStatus = (s: GithubStatus) => {
    qc.setQueryData(qk.github, s);
    qc.invalidateQueries({ queryKey: qk.status });
  };

  // Device flow: stop polling once connected or expired.
  useEffect(() => {
    if (!device) return;
    if (gh.data?.connected) {
      setDevice(null);
      toast.success(`Connected to GitHub as ${gh.data.login ?? "you"}`);
      qc.invalidateQueries({ queryKey: qk.status });
      return;
    }
    const left = device.startedAt + device.expires_in * 1000 - Date.now();
    const t = window.setTimeout(() => {
      setDevice(null);
      toast.error("The GitHub sign-in code expired. Start again.");
    }, Math.max(0, left));
    return () => window.clearTimeout(t);
  }, [device, gh.data, qc, toast]);

  const connect = useMutation({
    mutationFn: api.githubConnect,
    onSuccess: (s) => {
      setStatus(s);
      toast.success(`Connected to GitHub as ${s.login ?? "you"} — fetching your activity`);
    },
    onError: (err) => toast.error(`GitHub connection failed: ${err.message}`),
  });
  const startDevice = useMutation({
    mutationFn: api.githubDeviceStart,
    onSuccess: (d) => setDevice({ ...d, startedAt: Date.now() }),
    onError: (err) => toast.error(`Couldn't start GitHub sign-in: ${err.message}`),
  });
  const disconnect = useMutation({
    mutationFn: api.githubDisconnect,
    onSuccess: (s) => {
      setStatus(s);
      toast.success("GitHub disconnected");
    },
    onError: (err) => toast.error(`Couldn't disconnect: ${err.message}`),
  });

  const s = gh.data;
  return (
    <div className="card connection-card">
      <div className="connection-head">
        <Icon name="github" size={22} />
        <h3>GitHub</h3>
        {s && (
          <span className={`pill ${s.connected ? "pill-ok" : ""}`}>{s.connected ? `@${s.login}` : "Not connected"}</span>
        )}
      </div>
      <p className="muted small">
        Your recent repositories and commits tell the brief what you're working on right now. Repositories linked to a
        research project are always tracked.
      </p>
      {s?.last_error && (
        <div className="callout callout-error" role="alert">
          <Icon name="alert" />
          <div className="callout-body">
            <span>{s.last_error}</span>
          </div>
        </div>
      )}

      {gh.isLoading ? (
        <SkeletonLines lines={3} />
      ) : gh.isError ? (
        <ErrorBox error={gh.error} onRetry={() => gh.refetch()} />
      ) : !s ? null : s.connected ? (
        <>
          <p className="small">
            Connected {s.mode ? MODE_LABEL[s.mode] : ""}. Last refreshed {relTime(s.last_refresh_at)}.
          </p>
          {refresh.running && <JobProgress job={refresh.job} label="Refreshing" />}
          <div className="card-actions">
            <button type="button" className="btn btn-sm" onClick={refresh.start} disabled={refresh.running}>
              {refresh.running ? <Spinner /> : <Icon name="refresh" />} Refresh
            </button>
            <button
              type="button"
              className="btn btn-sm btn-ghost btn-danger"
              disabled={disconnect.isPending}
              onClick={() => window.confirm("Disconnect GitHub? The stored token is forgotten.") && disconnect.mutate()}
            >
              Disconnect
            </button>
          </div>
          {s.focus_summary && (
            <div className="focus-summary">
              <h4 className="control-label">Current focus</h4>
              <Markdown className="small">{s.focus_summary}</Markdown>
            </div>
          )}
          {s.projects.length > 0 && <RepoList repos={s.projects} />}
        </>
      ) : (
        <ConnectOptions
          status={s}
          busy={connect.isPending || startDevice.isPending}
          device={device}
          onGhCli={() => connect.mutate({ mode: "gh_cli" })}
          onPat={(token) => connect.mutateAsync({ mode: "pat", token })}
          onDevice={() => startDevice.mutate()}
          onCancelDevice={() => setDevice(null)}
        />
      )}

      {settings && (
        <div className="settings-sub">
          <Row label="Activity window" hint="How far back to look at your GitHub activity.">
            <span className="input-suffix">
              <NumberInput
                aria-label="GitHub lookback days"
                value={settings.github_lookback_days}
                min={3}
                max={180}
                onCommit={(v) => onSettings({ github_lookback_days: v })}
              />
              days
            </span>
          </Row>
          <Switch
            checked={settings.github_include_private}
            onChange={(v) => onSettings({ github_include_private: v })}
            label="Include private repositories"
            description="Their names and summaries stay on this server."
          />
        </div>
      )}
    </div>
  );
}

function ConnectOptions({
  status,
  busy,
  device,
  onGhCli,
  onPat,
  onDevice,
  onCancelDevice,
}: {
  status: GithubStatus;
  busy: boolean;
  device: GithubDeviceStart | null;
  onGhCli: () => void;
  onPat: (token: string) => Promise<unknown>;
  onDevice: () => void;
  onCancelDevice: () => void;
}) {
  const [token, setToken] = useState("");
  const toast = useToast();
  const submitPat = async (e: FormEvent) => {
    e.preventDefault();
    const t = token.trim();
    if (!t) return;
    try {
      await onPat(t);
      setToken("");
    } catch {
      /* error toast shown by the mutation */
    }
  };

  if (device) {
    return (
      <div className="device-flow">
        <p>
          Open{" "}
          <a href={device.verification_uri} target="_blank" rel="noopener noreferrer">
            {device.verification_uri.replace(/^https?:\/\//, "")}
          </a>{" "}
          and enter this code:
        </p>
        <div className="device-code">
          <code>{device.user_code}</code>
          <button
            type="button"
            className="icon-btn"
            aria-label="Copy code"
            onClick={() =>
              navigator.clipboard?.writeText(device.user_code).then(
                () => toast.info("Code copied"),
                () => toast.error("Couldn't copy — select it manually"),
              )
            }
          >
            <Icon name="copy" />
          </button>
        </div>
        <p className="muted small">
          <Spinner size={12} /> Waiting for you to approve on GitHub…
        </p>
        <button type="button" className="btn btn-ghost btn-sm" onClick={onCancelDevice}>
          Cancel
        </button>
      </div>
    );
  }

  return (
    <div className="connect-options">
      {status.available_modes.gh_cli && status.gh_cli_login && (
        <button type="button" className="btn btn-primary" onClick={onGhCli} disabled={busy}>
          <Icon name="github" /> Use this server's GitHub login ({status.gh_cli_login})
        </button>
      )}
      {status.available_modes.oauth && (
        <button type="button" className="btn" onClick={onDevice} disabled={busy}>
          <Icon name="github" /> Sign in with GitHub
        </button>
      )}
      <form className="pat-form" onSubmit={submitPat} autoComplete="off">
        <label className="field grow">
          <span>Personal access token (read-only scopes are enough)</span>
          <input
            type="password"
            name="github-pat"
            autoComplete="off"
            spellCheck={false}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="github_pat_…"
          />
        </label>
        <button type="submit" className="btn" disabled={!token.trim() || busy}>
          {busy ? <Spinner /> : null} Connect
        </button>
      </form>
    </div>
  );
}

/** GitHub repositories with activity ("Repositories" in the UI; research projects are separate). */
function RepoList({ repos }: { repos: GithubProject[] }) {
  const qc = useQueryClient();
  const toast = useToast();
  const toggle = useMutation({
    mutationFn: ({ name, included }: { name: string; included: boolean }) => api.patchGithubProject(name, included),
    onMutate: async ({ name, included }) => {
      await qc.cancelQueries({ queryKey: qk.github });
      const prev = qc.getQueryData<GithubStatus>(qk.github);
      qc.setQueryData<GithubStatus>(qk.github, (old) =>
        old ? { ...old, projects: old.projects.map((p) => (p.full_name === name ? { ...p, included } : p)) } : old,
      );
      return { prev };
    },
    onError: (err, _v, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.github, ctx.prev);
      toast.error(`Couldn't update the repository: ${err.message}`);
    },
  });

  return (
    <div className="repos">
      <h4 className="control-label">Repositories ({repos.length})</h4>
      <ul className="repo-list">
        {repos.map((p) => (
          <li key={p.full_name} className={`repo${p.included ? "" : " excluded"}`}>
            <div className="repo-head">
              <a href={p.html_url} target="_blank" rel="noopener noreferrer" className="repo-name">
                {p.full_name}
              </a>
              {p.private && <span className="pill">private</span>}
              {p.is_starred_only && <span className="pill">starred</span>}
              {p.language && <span className="muted small">{p.language}</span>}
              <span className="spacer" />
              <label className="inline-switch" title="Use as a brief signal">
                <span className="sr-only">Include {p.full_name} in the brief</span>
                <input
                  type="checkbox"
                  role="switch"
                  className="switch"
                  checked={p.included}
                  onChange={(e) => toggle.mutate({ name: p.full_name, included: e.target.checked })}
                />
              </label>
            </div>
            {(p.summary || p.description) && <Markdown className="small repo-summary">{p.summary ?? p.description}</Markdown>}
            <div className="meta">
              {p.last_activity_at && <span>active {relTime(p.last_activity_at)}</span>}
              {p.keywords.slice(0, 8).map((k) => (
                <span key={k} className="chip chip-soft">
                  {k}
                </span>
              ))}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
