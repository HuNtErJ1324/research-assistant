import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../api/client";
import { qk, useBrief, useBriefs, usePollJob, useStatus } from "../api/queries";
import type { Brief, BriefItem, BriefSection, BriefSummary } from "../api/types";
import { BriefCard } from "../components/BriefCard";
import { Icon, Spinner } from "../components/Icon";
import { Markdown } from "../components/Markdown";
import { useToast } from "../components/Toast";
import { EmptyState, ErrorBox, JobProgress, SkeletonCards } from "../components/ui";
import { fmtDate, fmtDuration, fmtLongDate, nextBriefLabel, relTime, SECTION_LABEL, todayIso } from "../lib/format";

const SECTIONS: BriefSection[] = ["focus", "skim", "new"];

export function TodayPage() {
  const { date } = useParams<{ date?: string }>();
  const qc = useQueryClient();
  const toast = useToast();
  const status = useStatus();
  const serverToday = status.data?.now.slice(0, 10) ?? todayIso();
  const isToday = !date || date === serverToday;
  const key = date ?? "today";
  const brief = useBrief(key);
  const briefs = useBriefs();
  const [jobId, setJobId] = useState<number | null>(null);

  const generate = useMutation({
    mutationFn: (force: boolean) => api.generateBrief({ date: date ?? null, force }),
    onSuccess: (job) => {
      setJobId(job.id);
      qc.setQueryData(qk.job(job.id), job);
      qc.invalidateQueries({ queryKey: qk.brief(key) });
      qc.invalidateQueries({ queryKey: qk.status });
    },
    onError: (err) => toast.error(`Couldn't start the brief: ${err.message}`),
  });

  const runningJobId = jobId ?? (brief.data?.status === "running" ? brief.data.job_id : null);
  const { job } = usePollJob(runningJobId, (j) => {
    setJobId(null);
    qc.invalidateQueries({ queryKey: ["brief"] });
    qc.invalidateQueries({ queryKey: qk.briefs });
    qc.invalidateQueries({ queryKey: qk.status });
    if (j.status === "failed") toast.error(`Brief failed: ${j.error ?? "unknown error"}`);
  });

  const jobActive = runningJobId != null && (!job || job.status === "queued" || job.status === "running");
  const generating = generate.isPending || jobActive || brief.data?.status === "running";

  const regenerate = () => {
    if (window.confirm("Regenerate this brief? The current one will be replaced (feedback on it is kept in history).")) {
      generate.mutate(true);
    }
  };

  const shownDate = brief.data?.date ?? date ?? serverToday;
  // Without papers and without the agent harness (which could sync alphaXiv first) a brief can only fail.
  const claude = status.data?.claude?.state;
  const nothingToBrief =
    !!status.data &&
    status.data.library_count + status.data.inbox_count === 0 &&
    (claude === "missing" || claude === "signed_out");

  return (
    <div className="page page-narrow">
      <header className="page-head">
        <div>
          <p className="eyebrow">{isToday ? "Today" : "Brief"}</p>
          <h1 className="page-title">{fmtLongDate(shownDate)}</h1>
        </div>
        <div className="page-actions">
          <BriefHistory list={briefs.data ?? []} current={shownDate} today={serverToday} />
          {brief.data && brief.data.status !== "running" && !generating && isToday && (
            <button type="button" className="btn btn-sm" onClick={regenerate}>
              <Icon name="refresh" /> Regenerate
            </button>
          )}
        </div>
      </header>

      {brief.isLoading ? (
        <SkeletonCards count={3} />
      ) : brief.isError ? (
        <ErrorBox error={brief.error} onRetry={() => brief.refetch()} />
      ) : generating ? (
        <div className="card progress-card">
          <h2>Writing your brief…</h2>
          <p className="muted">
            Reading your library, interests and recent activity, then searching alphaXiv for new work. This usually
            takes one to three minutes; you can leave this page.
          </p>
          <JobProgress job={job} />
        </div>
      ) : !brief.data ? (
        isToday && nothingToBrief ? (
          <NothingToBriefYet sampleLoaded={!!status.data?.demo} />
        ) : isToday ? (
          <EmptyState icon="today" title="No brief yet today">
            <p>
              {status.data?.next_brief_at
                ? `The next scheduled brief is ${nextBriefLabel(status.data.next_brief_at)}. `
                : ""}
              You can also write one now.
            </p>
            <button type="button" className="btn btn-primary" onClick={() => generate.mutate(false)}>
              <Icon name="sparkle" /> Generate today's brief
            </button>
          </EmptyState>
        ) : (
          <EmptyState icon="history" title={`No brief for ${fmtDate(date!)}`}>
            <Link to="/" className="btn">
              Go to today
            </Link>
          </EmptyState>
        )
      ) : brief.data.status === "failed" ? (
        <div className="callout callout-error" role="alert">
          <Icon name="alert" />
          <div className="callout-body">
            <strong>This brief failed.</strong>
            <span>{brief.data.error ?? "Unknown error."}</span>
            {isToday && (
              <button type="button" className="btn btn-sm" onClick={() => generate.mutate(true)}>
                Try again
              </button>
            )}
          </div>
        </div>
      ) : (
        <BriefView brief={brief.data} />
      )}
    </div>
  );
}

/** An empty library and no agent harness: say what a brief is made from, and where to get it. */
function NothingToBriefYet({ sampleLoaded }: { sampleLoaded: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const load = useMutation({
    mutationFn: api.seedDemo,
    onSuccess: (r) => {
      qc.invalidateQueries();
      toast.success(`Loaded the sample library: ${r.papers} papers, ${r.projects} projects and ${r.briefs} briefs.`);
    },
    onError: (err) => toast.error(`Couldn't load the sample library: ${err.message}`),
  });
  return (
    <EmptyState icon="today" title="Nothing to base a brief on yet">
      <p>
        Each brief picks papers from your reading list, ranked by your research interests and projects; with the
        agent harness set up it also searches alphaXiv for new ones. Bring some papers in first:
      </p>
      <div className="empty-actions">
        <Link to="/import" className="btn btn-primary">
          <Icon name="import" /> Import papers
        </Link>
        <Link to="/interests" className="btn">
          <Icon name="interests" /> Add interests
        </Link>
        <Link to="/settings#connections" className="btn">
          <Icon name="settings" /> Connect alphaXiv, Zotero or GitHub
        </Link>
      </div>
      {!sampleLoaded && (
        <p className="small">
          Or look around first:{" "}
          <button type="button" className="link-btn" onClick={() => load.mutate()} disabled={load.isPending}>
            {load.isPending && <Spinner size={12} />} load the sample library
          </button>{" "}
          (real arXiv papers with made-up notes, projects and briefs).
        </p>
      )}
    </EmptyState>
  );
}

function BriefHistory({ list, current, today }: { list: BriefSummary[]; current: string; today: string }) {
  const navigate = useNavigate();
  const dates = list.map((b) => b.date);
  if (!dates.includes(current)) dates.push(current);
  dates.sort().reverse(); // newest first
  const idx = dates.indexOf(current);
  const newer = idx > 0 ? dates[idx - 1] : null;
  const older = idx < dates.length - 1 ? dates[idx + 1] : null;
  const go = (d: string) => navigate(d === today ? "/" : `/brief/${d}`);
  const headline = (d: string) => list.find((b) => b.date === d)?.headline;

  if (list.length === 0) return null;
  return (
    <div className="brief-history">
      <button
        type="button"
        className="icon-btn"
        disabled={!older}
        onClick={() => older && go(older)}
        aria-label={older ? `Older brief (${fmtDate(older)})` : "No older brief"}
      >
        <Icon name="left" />
      </button>
      <select aria-label="Past briefs" value={current} onChange={(e) => go(e.target.value)}>
        {dates.map((d) => {
          const h = headline(d);
          return (
            <option key={d} value={d}>
              {d === today ? "Today" : fmtDate(d)}
              {h ? ` — ${h.length > 48 ? `${h.slice(0, 47)}…` : h}` : ""}
            </option>
          );
        })}
      </select>
      <button
        type="button"
        className="icon-btn"
        disabled={!newer}
        onClick={() => newer && go(newer)}
        aria-label={newer ? `Newer brief (${fmtDate(newer)})` : "No newer brief"}
      >
        <Icon name="right" />
      </button>
    </div>
  );
}

function BriefView({ brief }: { brief: Brief }) {
  const bySection = (s: BriefSection): BriefItem[] =>
    brief.items.filter((i) => i.section === s).sort((a, b) => a.rank - b.rank);

  return (
    <article className="brief">
      {brief.kind === "fallback" && (
        <div className="callout callout-subtle" role="note">
          <Icon name="info" />
          <div className="callout-body">
            <span>
              This is a simple fallback brief assembled without the AI writer
              {brief.error ? `: ${brief.error}` : "."}
            </span>
          </div>
        </div>
      )}
      {brief.kind === "ai" && brief.error && (
        <div className="callout callout-subtle" role="note">
          <Icon name="alert" />
          <div className="callout-body">
            <strong>Incomplete brief.</strong>
            <span>{brief.error}</span>
          </div>
        </div>
      )}
      {brief.headline && <h2 className="brief-headline">{brief.headline}</h2>}
      <Markdown className="brief-intro">{brief.intro_md}</Markdown>

      {brief.nudges.length > 0 && (
        <ul className="nudges" aria-label="Nudges">
          {brief.nudges.map((n, i) => (
            <li key={i}>
              <Icon name="sparkle" size={16} />
              <Markdown inline>{n}</Markdown>
            </li>
          ))}
        </ul>
      )}

      {SECTIONS.map((s) => {
        const items = bySection(s);
        if (!items.length) return null;
        return (
          <section key={s} className={`brief-section section-${s}`} aria-labelledby={`sec-${s}`}>
            <h2 id={`sec-${s}`} className="section-title">
              {SECTION_LABEL[s]}
              {s !== "focus" && <span className="count">{items.length}</span>}
            </h2>
            <div className={s === "skim" ? "grid-cards" : "stack"}>
              {items.map((item, i) => (
                <BriefCard key={item.id} item={item} large={s === "focus" && i === 0} />
              ))}
            </div>
          </section>
        );
      })}

      {brief.items.length === 0 && (
        <EmptyState icon="library" title="Nothing to suggest today">
          <p>Add a few papers or interests and the next brief will have more to work with.</p>
        </EmptyState>
      )}

      <footer className="brief-foot muted small">
        <span>Written {relTime(brief.finished_at ?? brief.created_at)}</span>
        {brief.model && <span>{brief.model}</span>}
        {brief.duration_ms != null && <span>{fmtDuration(brief.duration_ms)}</span>}
        {brief.cost_usd != null && <span>${brief.cost_usd.toFixed(2)}</span>}
        <a href="/feed/briefs.atom">Atom feed</a>
      </footer>
    </article>
  );
}
