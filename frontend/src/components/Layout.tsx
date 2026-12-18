import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { invalidateForJob, qk, useMe, useStatus } from "../api/queries";
import type { Me } from "../api/types";
import { jobLabel, nextBriefLabel, relTime } from "../lib/format";
import { useNow } from "../lib/hooks";
import { cycleTheme, useThemePref } from "../lib/theme";
import { Icon, Spinner, type IconName } from "./Icon";
import { SampleBanner } from "./SampleBanner";

interface NavItem {
  to: string;
  label: string;
  icon: IconName;
  match: (path: string) => boolean;
  mobile: boolean; // in the phone tab bar; the rest live in its "More" sheet
}

const NAV: NavItem[] = [
  { to: "/", label: "Today", icon: "today", match: (p) => p === "/" || p.startsWith("/brief"), mobile: true },
  { to: "/search", label: "Search", icon: "search", match: (p) => p.startsWith("/search"), mobile: false },
  { to: "/library", label: "Library", icon: "library", match: (p) => p.startsWith("/library"), mobile: true },
  { to: "/projects", label: "Projects", icon: "projects", match: (p) => p.startsWith("/projects"), mobile: true },
  { to: "/notes", label: "Notes", icon: "note", match: (p) => p.startsWith("/notes"), mobile: false },
  { to: "/discover", label: "Discover", icon: "discover", match: (p) => p.startsWith("/discover"), mobile: true },
  { to: "/import", label: "Import", icon: "import", match: (p) => p.startsWith("/import"), mobile: false },
  { to: "/interests", label: "Interests", icon: "interests", match: (p) => p.startsWith("/interests"), mobile: false },
  { to: "/settings", label: "Settings", icon: "settings", match: (p) => p.startsWith("/settings"), mobile: false },
];
const MORE = NAV.filter((n) => !n.mobile);

const THEME_TEXT = { dark: "Dark theme", light: "Light theme", system: "System theme" } as const;

export function ThemeToggle({ withLabel = false }: { withLabel?: boolean }) {
  const pref = useThemePref();
  const icon: IconName = pref === "dark" ? "moon" : pref === "light" ? "sun" : "monitor";
  const text = THEME_TEXT[pref];
  return (
    <button
      type="button"
      className={withLabel ? "btn btn-ghost btn-sm" : "icon-btn"}
      onClick={cycleTheme}
      aria-label={`${text} (click to change)`}
      title={`${text} — click to change`}
    >
      <Icon name={icon} />
      {withLabel && <span>{pref}</span>}
    </button>
  );
}

/** Refresh cached data whenever a background job seen in /api/status stops running. */
function useJobWatcher(): void {
  const qc = useQueryClient();
  const { data } = useStatus();
  const seen = useRef<Map<number, string>>(new Map());
  useEffect(() => {
    if (!data) return;
    const current = new Map(data.jobs_running.map((j) => [j.id, j.kind]));
    for (const [id, kind] of seen.current) if (!current.has(id)) invalidateForJob(qc, kind);
    seen.current = current;
  }, [data, qc]);
}

/**
 * Until a timezone is chosen (in Settings, or RA_TIMEZONE / TZ on the server), the server falls back to its
 * own zone or UTC. Adopt this browser's zone once instead, so "today" and the brief time match the user's.
 * "Today" may be another day now (and the sample library moves with it), so everything is fetched again.
 */
function useAdoptBrowserTimezone(): void {
  const qc = useQueryClient();
  const { data } = useStatus();
  const tried = useRef(false);
  const auto = data?.timezone_auto ?? false;
  useEffect(() => {
    if (!auto || tried.current) return;
    tried.current = true;
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!zone) return;
    api.updateSettings({ timezone: zone }).then(
      (s) => {
        qc.setQueryData(qk.settings, s);
        qc.invalidateQueries();
      },
      () => undefined, // an unknown zone keeps the server's; Settings can still change it
    );
  }, [auto, qc]);
}

const VIA_LABEL: Record<Me["via"], (me: Me) => string> = {
  tailscale: (me) => me.login ?? "tailscale",
  local: () => "local",
  token: () => "token",
  none: () => "open",
  dev: () => "dev mode",
};

/** Desktop statusline: sync state, running jobs, next brief, signed-in user. */
function Statusline() {
  const { data: s, isError } = useStatus();
  const { data: me } = useMe();
  useNow(30_000);
  const running = s?.jobs_running ?? [];
  const ax = s?.alphaxiv;
  const syncFailed = ax?.last_sync_status === "failed";

  return (
    <footer className="statusline" aria-label="Status">
      <span className="sl-mode">ra</span>
      {isError && !s ? (
        <span className="sl-seg err" role="status">
          <span className="dot err" /> offline — can't reach the server
        </span>
      ) : (
        <>
          <Link to="/settings#connections" className={`sl-seg${syncFailed ? " err" : ""}`} title={ax?.last_sync_error ?? undefined}>
            <span className={`dot ${syncFailed ? "err" : ax?.last_sync_at ? "ok" : ""}`} />
            alphaxiv{" "}
            {!ax ? "…" : syncFailed ? "sync failed" : ax.last_sync_at ? `synced ${relTime(ax.last_sync_at)}` : "never synced"}
            {ax && ` · ${ax.paper_count} papers`}
          </Link>
          <Link
            to="/settings#jobs"
            className="sl-seg sl-jobs"
            title={running.map((j) => `${jobLabel(j.kind)}${j.progress ? ` — ${j.progress}` : ""}`).join("\n") || undefined}
          >
            {running.length ? (
              <>
                <Spinner size={10} />
                {running.length === 1 ? jobLabel(running[0].kind).toLowerCase() : `${running.length} jobs`}
                {running.length === 1 && running[0].progress && <span className="sl-progress">— {running[0].progress}</span>}
              </>
            ) : (
              <span className="muted">idle</span>
            )}
          </Link>
        </>
      )}
      <span className="spacer" />
      {s?.next_brief_at && <span className="sl-seg">next brief {nextBriefLabel(s.next_brief_at)}</span>}
      {s && (
        <span className="sl-seg">
          {me ? VIA_LABEL[me.via](me) : "…"} · v{s.version}
        </span>
      )}
    </footer>
  );
}

/** Phones: a small floating indicator while jobs run (or when offline). */
function MobileJobIndicator() {
  const { data, isError } = useStatus();
  const running = data?.jobs_running ?? [];
  if (isError && !data) {
    return (
      <span className="job-indicator offline" role="status">
        <Icon name="alert" size={14} /> offline
      </span>
    );
  }
  if (!running.length) return null;
  const one = running.length === 1 ? running[0] : null;
  const text = one ? jobLabel(one.kind) : `${running.length} jobs running`;
  return (
    <Link to="/settings#jobs" className="job-indicator" aria-label={`${text}. Open jobs`}>
      <Spinner size={12} />
      <span className="job-indicator-text">{text}</span>
      {one?.progress && <span className="job-indicator-progress">— {one.progress}</span>}
    </Link>
  );
}

/** Phones: the fifth tab opens a sheet with the pages that don't fit the tab bar, plus the theme toggle. */
function MoreTab({ path }: { path: string }) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const sheet = useRef<HTMLDivElement>(null);
  const active = MORE.some((i) => i.match(path));

  useEffect(() => setOpen(false), [path]);
  useEffect(() => {
    if (!open) return;
    sheet.current?.querySelector<HTMLElement>("a")?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        button.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <>
      <button
        ref={button}
        type="button"
        className={`tab-more${active || open ? " active" : ""}`}
        aria-expanded={open}
        aria-controls="more-sheet"
        onClick={() => setOpen((v) => !v)}
      >
        <Icon name={open ? "x" : "menu"} size={21} />
        <span>More</span>
      </button>
      {open &&
        createPortal(
          <>
            <div className="sheet-backdrop" onClick={() => setOpen(false)} aria-hidden="true" />
            <div id="more-sheet" ref={sheet} className="more-sheet" role="dialog" aria-label="More pages">
              <nav aria-label="More pages">
                {MORE.map((item) => {
                  const on = item.match(path);
                  return (
                    <Link
                      key={item.to}
                      to={item.to}
                      className={on ? "active" : ""}
                      aria-current={on ? "page" : undefined}
                      onClick={() => setOpen(false)}
                    >
                      <Icon name={item.icon} size={20} />
                      <span>{item.label}</span>
                    </Link>
                  );
                })}
              </nav>
              <div className="more-foot">
                <ThemeToggle withLabel />
              </div>
            </div>
          </>,
          document.body,
        )}
    </>
  );
}

export function Layout({ path, inert, children }: { path: string; inert: boolean; children: ReactNode }) {
  const { data: status } = useStatus();
  useJobWatcher();
  useAdoptBrowserTimezone();
  return (
    <div className="app" inert={inert}>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <aside className="sidebar" aria-label="Primary">
        <Link to="/" className="brand">
          <img src="/icons/icon.svg?v=2" alt="" width={24} height={24} />
          <span>Research Assist</span>
        </Link>
        <nav className="side-nav">
          {NAV.map((item) => {
            const active = item.match(path);
            return (
              <Link key={item.to} to={item.to} className={active ? "active" : ""} aria-current={active ? "page" : undefined}>
                <Icon name={item.icon} />
                <span>{item.label}</span>
                {item.to === "/library" && !!status?.inbox_count && (
                  <span className="nav-count" title={`${status.inbox_count} in inbox`}>
                    {status.inbox_count}
                  </span>
                )}
              </Link>
            );
          })}
        </nav>
        <div className="sidebar-foot">
          <ThemeToggle withLabel />
        </div>
      </aside>

      <main id="main" className="main" tabIndex={-1}>
        <div className="mobile-indicator">
          <MobileJobIndicator />
        </div>
        <SampleBanner />
        {children}
      </main>

      <Statusline />

      <nav className="tabbar" aria-label="Primary">
        {NAV.filter((n) => n.mobile).map((item) => {
          const active = item.match(path);
          return (
            <Link key={item.to} to={item.to} className={active ? "active" : ""} aria-current={active ? "page" : undefined}>
              <Icon name={item.icon} size={21} />
              <span>{item.label}</span>
            </Link>
          );
        })}
        <MoreTab path={path} />
      </nav>
    </div>
  );
}
