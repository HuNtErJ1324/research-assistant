import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";
import { useLocation } from "react-router-dom";
import { api } from "../api/client";
import { qk, useClaudeBlocked, useJobRunner, useMe, useSettings, useStatus } from "../api/queries";
import type { AppSettings, Me, SettingsPatch, SystemStatus } from "../api/types";
import { ConnectClaude } from "../components/ConnectClaude";
import { Icon, Spinner } from "../components/Icon";
import { useToast } from "../components/Toast";
import { ChipsInput, ErrorBox, JobProgress, Segmented, SkeletonCards, Switch } from "../components/ui";
import { fmtDateTime, nextBriefLabel, relTime } from "../lib/format";
import { setThemePref, useThemePref, type ThemePref } from "../lib/theme";
import { ClaudeCard } from "./settings/ClaudeCard";
import { CommitInput, NumberInput, Row } from "./settings/fields";
import { GithubCard } from "./settings/GithubCard";
import { JobsTable } from "./settings/JobsTable";
import { SourcesSection } from "./settings/Sources";
import { ZoteroCard } from "./settings/ZoteroCard";

const MODEL_SUGGESTIONS = ["haiku", "sonnet", "opus"];

const SECTIONS = [
  ["connections", "Connections"],
  ["sources", "Sources"],
  ["brief", "Brief"],
  ["sync", "Sync"],
  ["search", "Search"],
  ["access", "Access"],
  ["appearance", "Appearance"],
  ["jobs", "Jobs"],
] as const;

function useUpdateSettings() {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: (p: SettingsPatch) => api.updateSettings(p),
    onMutate: async (p) => {
      await qc.cancelQueries({ queryKey: qk.settings });
      const prev = qc.getQueryData<AppSettings>(qk.settings);
      const fields = Object.fromEntries(Object.entries(p).filter(([, v]) => v !== undefined && v !== null));
      qc.setQueryData<AppSettings>(qk.settings, (old) => (old ? { ...old, ...fields } : old));
      return { prev };
    },
    onError: (err, _p, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.settings, ctx.prev);
      toast.error(`Setting not saved: ${err.message}`);
    },
    onSuccess: (s, p) => {
      qc.setQueryData(qk.settings, s);
      // A new timezone can change which day is "today" (briefs, the sample library): fetch everything again.
      qc.invalidateQueries(p.timezone ? undefined : { queryKey: qk.status });
      toast.success("Saved");
    },
  });
}

export function SettingsPage() {
  const settings = useSettings();
  const status = useStatus();
  const update = useUpdateSettings();
  const set = (p: SettingsPatch) => update.mutate(p);
  const { hash } = useLocation();

  useEffect(() => {
    if (!hash) return;
    const el = document.getElementById(hash.slice(1));
    el?.scrollIntoView({ block: "start" });
  }, [hash, settings.isSuccess]);

  return (
    <div className="page page-narrow settings">
      <header className="page-head">
        <div>
          <h1 className="page-title">Settings</h1>
        </div>
      </header>
      <nav className="settings-toc" aria-label="Settings sections">
        {SECTIONS.map(([id, label]) => (
          <a key={id} href={`#${id}`}>
            {label}
          </a>
        ))}
      </nav>

      <section id="connections" className="settings-section" aria-labelledby="h-connections">
        <h2 id="h-connections" className="section-title">
          Connections
        </h2>
        <div className="stack">
          <ClaudeCard status={status.data} />
          <AlphaxivCard status={status.data} />
          <GithubCard settings={settings.data} onSettings={set} />
          <ZoteroCard />
        </div>
      </section>

      <SourcesSection />

      {settings.isLoading ? (
        <SkeletonCards count={3} />
      ) : settings.isError ? (
        <ErrorBox error={settings.error} onRetry={() => settings.refetch()} />
      ) : settings.data ? (
        <SettingsForm s={settings.data} status={status.data} set={set} />
      ) : null}

      <section id="appearance" className="settings-section" aria-labelledby="h-appearance">
        <h2 id="h-appearance" className="section-title">
          Appearance
        </h2>
        <div className="card">
          <Row label="Theme" hint="Dark Rosé Pine by default; Dawn is the light variant. Stored on this device.">
            <ThemePicker />
          </Row>
        </div>
      </section>

      <section id="jobs" className="settings-section" aria-labelledby="h-jobs">
        <h2 id="h-jobs" className="section-title">
          Jobs
        </h2>
        <div className="card">
          <JobsTable />
        </div>
      </section>

      {status.data && (
        <p className="muted small settings-foot">
          Research Assist v{status.data.version} · server time {fmtDateTime(status.data.now)} ({status.data.timezone})
        </p>
      )}
    </div>
  );
}

function ThemePicker() {
  const pref = useThemePref();
  return (
    <Segmented<ThemePref>
      label="Theme"
      size="sm"
      value={pref}
      onChange={setThemePref}
      options={[
        { value: "dark", label: "Rosé Pine" },
        { value: "light", label: "Dawn" },
        { value: "system", label: "System" },
      ]}
    />
  );
}

function AlphaxivCard({ status }: { status?: SystemStatus }) {
  const sync = useJobRunner("alphaxiv_sync", {
    invalidate: [["papers"], qk.folders, qk.tags],
    successMessage: "alphaXiv library synced",
  });
  const outbox = useJobRunner("alphaxiv_outbox", { successMessage: "Pending changes pushed to alphaXiv" });
  const claudeBlocked = useClaudeBlocked();
  const ax = status?.alphaxiv;
  return (
    <div className="card connection-card">
      <div className="connection-head">
        <Icon name="library" size={22} />
        <h3>alphaXiv</h3>
        {ax && (
          <span className={`pill ${ax.last_sync_status === "failed" ? "pill-err" : ax.last_sync_at ? "pill-ok" : ""}`}>
            {ax.last_sync_status === "failed" ? "Last sync failed" : ax.last_sync_at ? "Synced" : "Never synced"}
          </span>
        )}
      </div>
      <p className="muted small">Your alphaXiv folders are mirrored here through the server's agent harness.</p>
      {!ax ? (
        <SkeletonCards count={1} />
      ) : (
        <>
          <dl className="stats">
            <div>
              <dt>Last sync</dt>
              <dd title={fmtDateTime(ax.last_sync_at)}>{relTime(ax.last_sync_at)}</dd>
            </div>
            <div>
              <dt>Papers</dt>
              <dd>{ax.paper_count}</dd>
            </div>
            <div>
              <dt>Folders</dt>
              <dd>{ax.folder_count}</dd>
            </div>
            <div>
              <dt>Pending pushes</dt>
              <dd>{ax.pending_outbox}</dd>
            </div>
            <div>
              <dt>Failed pushes</dt>
              <dd className={ax.failed_outbox ? "error-text" : ""}>{ax.failed_outbox}</dd>
            </div>
          </dl>
          {ax.last_sync_error && <p className="error-text small">{ax.last_sync_error}</p>}
        </>
      )}
      {sync.running && <JobProgress job={sync.job} label="Sync" />}
      {outbox.running && <JobProgress job={outbox.job} label="Push" />}
      {claudeBlocked ? (
        // Pending pushes wait for the harness; the scheduler sends them, and syncs, once it is signed in.
        <ConnectClaude state={claudeBlocked} what="alphaXiv syncs" link={false} />
      ) : (
        <div className="card-actions">
          <button type="button" className="btn btn-sm btn-primary" onClick={sync.start} disabled={sync.running}>
            {sync.running ? <Spinner /> : <Icon name="refresh" />} Sync now
          </button>
          {!!ax && ax.pending_outbox + ax.failed_outbox > 0 && (
            <button type="button" className="btn btn-sm" onClick={outbox.start} disabled={outbox.running}>
              Push pending changes
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/** Who may use this server (RA_AUTH) and how this browser got in. */
function AccessSummary({ me }: { me: Me }) {
  const how =
    me.via === "tailscale"
      ? `You're signed in as ${me.name ? `${me.name} (${me.login})` : me.login} via Tailscale.`
      : me.via === "token"
        ? "You're signed in with this server's access token."
        : me.via === "local"
          ? "You're using it from the server's own machine."
          : me.via === "dev"
            ? "Development mode: no sign-in (RA_DEV_NO_AUTH)."
            : "There is no sign-in: anyone who can reach this port can use it.";
  const mode: Record<Me["auth"], string> = {
    local: "Only this computer can open Research Assist (RA_AUTH=local). To use it from your other devices, run it with RA_AUTH=token or RA_AUTH=tailscale (see docs/DEPLOY.md).",
    token: "Anyone with the access token can open it (RA_AUTH=token). `research-assist token` on the server prints the token and a sign-in link.",
    tailscale: "People on your tailnet whose login is allowed below can open it (RA_AUTH=tailscale, behind tailscale serve).",
    none: "No sign-in (RA_AUTH=none). The Docker setup publishes the port on 127.0.0.1 only, so only this computer reaches it; use RA_AUTH=token before exposing it further.",
  };
  return (
    <>
      <p className="small">{how}</p>
      <p className="muted small">{mode[me.auth]}</p>
      {me.via === "token" && (
        <p className="small">
          <a href="/auth/logout">Sign out on this device</a>
        </p>
      )}
    </>
  );
}

function SettingsForm({ s, status, set }: { s: AppSettings; status?: SystemStatus; set: (p: SettingsPatch) => void }) {
  const me = useMe();
  const timezones = useMemo(() => {
    try {
      return (Intl as unknown as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf?.("timeZone") ?? [];
    } catch {
      return [];
    }
  }, []);

  return (
    <>
      <section id="brief" className="settings-section" aria-labelledby="h-brief">
        <h2 id="h-brief" className="section-title">
          Daily brief
        </h2>
        <div className="card">
          <Switch
            checked={s.brief_enabled}
            onChange={(v) => set({ brief_enabled: v })}
            label="Write a brief every day"
            description={
              s.brief_enabled && status?.next_brief_at
                ? `Next one ${nextBriefLabel(status.next_brief_at)} (${fmtDateTime(status.next_brief_at)}).`
                : "Off — you can still generate one from Today."
            }
          />
          <Row label="Time" hint="Local time in the timezone below." htmlFor="brief-time">
            <CommitInput
              id="brief-time"
              type="time"
              value={s.brief_time}
              onCommit={(v) => /^([01]\d|2[0-3]):[0-5]\d$/.test(v) && set({ brief_time: v })}
            />
          </Row>
          <Row label="Timezone" htmlFor="tz">
            <CommitInput
              id="tz"
              list="tz-list"
              value={s.timezone}
              spellCheck={false}
              onCommit={(v) => v.trim() && set({ timezone: v.trim() })}
            />
            <datalist id="tz-list">
              {timezones.map((tz) => (
                <option key={tz} value={tz} />
              ))}
            </datalist>
          </Row>
          <Row label="New papers" hint="Fresh papers from alphaXiv per brief (0–15)." htmlFor="new-count">
            <NumberInput id="new-count" value={s.brief_new_count} min={0} max={15} onCommit={(v) => set({ brief_new_count: v })} />
          </Row>
          <Row label="Quick reads" hint="Short skims from your list (0–6)." htmlFor="skim-count">
            <NumberInput id="skim-count" value={s.brief_skim_count} min={0} max={6} onCommit={(v) => set({ brief_skim_count: v })} />
          </Row>
          <datalist id="model-list">
            {MODEL_SUGGESTIONS.map((m) => (
              <option key={m} value={m} />
            ))}
          </datalist>
          <Row label="Brief model" hint="Writes the brief." htmlFor="m-brief">
            <CommitInput id="m-brief" list="model-list" value={s.brief_model} onCommit={(v) => v.trim() && set({ brief_model: v.trim() })} />
          </Row>
          <Row label="Q&A model" hint={"Answers “Ask this paper”."} htmlFor="m-qa">
            <CommitInput id="m-qa" list="model-list" value={s.qa_model} onCommit={(v) => v.trim() && set({ qa_model: v.trim() })} />
          </Row>
          <Row label="Bridge model" hint="Relays plain alphaXiv calls; a small model is enough." htmlFor="m-bridge">
            <CommitInput id="m-bridge" list="model-list" value={s.bridge_model} onCommit={(v) => v.trim() && set({ bridge_model: v.trim() })} />
          </Row>
        </div>
      </section>

      <section id="sync" className="settings-section" aria-labelledby="h-sync">
        <h2 id="h-sync" className="section-title">
          Sync
        </h2>
        <div className="card">
          <Row label="Sync every" hint="How often to pull your alphaXiv library." htmlFor="sync-h">
            <span className="input-suffix">
              <NumberInput id="sync-h" value={s.sync_interval_hours} min={1} max={48} onCommit={(v) => set({ sync_interval_hours: v })} />
              hours
            </span>
          </Row>
          <Switch
            checked={s.alphaxiv_two_way_sync}
            onChange={(v) => set({ alphaxiv_two_way_sync: v })}
            label="Two-way sync"
            description="When on, status changes made here are written back to your alphaXiv folders (Want to read, Reading, Completed), and papers you add are saved there too. Custom folders are never changed. When off, alphaXiv is only read."
          />
        </div>
      </section>

      <section id="search" className="settings-section" aria-labelledby="h-search">
        <h2 id="h-search" className="section-title">
          Search
        </h2>
        <div className="card">
          <Switch
            checked={s.semantic_search}
            onChange={(v) => set({ semantic_search: v })}
            label="Semantic search"
            description={
              status
                ? `Local embeddings${status.embeddings_model ? ` (${status.embeddings_model})` : ""}: ${status.embeddings_indexed} papers indexed.`
                : "Local embeddings for meaning-based search."
            }
          />
        </div>
      </section>

      <section id="access" className="settings-section" aria-labelledby="h-access">
        <h2 id="h-access" className="section-title">
          Access
        </h2>
        <div className="card">
          {me.data && <AccessSummary me={me.data} />}
          {me.data?.auth === "tailscale" && (
            <div className="field">
              <span>Allowed Tailscale logins</span>
              <ChipsInput
                label="Allowed Tailscale logins"
                value={s.allowed_logins}
                placeholder="name@example.com"
                normalize={(v) => v.trim()}
                onChange={(v) => {
                  // The node's owner always gets in. Anyone else signed in via Tailscale is in the list,
                  // so dropping their own login from it locks them out.
                  const self = me.data?.via === "tailscale" ? me.data.login : null;
                  const listed = (list: string[]) => !!self && list.some((l) => l.toLowerCase() === self.toLowerCase());
                  if (listed(s.allowed_logins) && !listed(v)) {
                    if (!window.confirm(`Unless you own this server's Tailscale node, removing your own login (${self}) locks you out. Save anyway?`)) return;
                  }
                  set({ allowed_logins: v });
                }}
              />
              <p className="setting-hint">The owner of this Tailscale node can always get in. Add other people's logins to let them in too.</p>
            </div>
          )}
        </div>
      </section>
    </>
  );
}
