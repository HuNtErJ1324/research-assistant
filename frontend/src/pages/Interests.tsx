import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import { qk, useClaudeBlocked, useJobRunner } from "../api/queries";
import type { Interest, InterestPatch } from "../api/types";
import { ConnectClaude } from "../components/ConnectClaude";
import { Icon, Spinner } from "../components/Icon";
import { useToast } from "../components/Toast";
import { ChipsInput, EmptyState, ErrorBox, JobProgress, SkeletonCards, Switch } from "../components/ui";

const SOURCE_LABEL: Record<Interest["source"], string> = {
  library: "from library",
  github: "from GitHub",
  manual: "added by you",
  suggested: "suggested",
};

function useInterestMutations() {
  const qc = useQueryClient();
  const toast = useToast();
  const patch = useMutation({
    mutationFn: ({ id, p }: { id: number; p: InterestPatch }) => api.patchInterest(id, p),
    onMutate: async ({ id, p }) => {
      await qc.cancelQueries({ queryKey: qk.interests });
      const prev = qc.getQueryData<Interest[]>(qk.interests);
      const fields = Object.fromEntries(Object.entries(p).filter(([, v]) => v !== undefined && v !== null));
      qc.setQueryData<Interest[]>(qk.interests, (old) => old?.map((i) => (i.id === id ? { ...i, ...fields } : i)));
      return { prev };
    },
    onError: (err, _v, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.interests, ctx.prev);
      toast.error(`Couldn't update interest: ${err.message}`);
    },
    onSuccess: (updated) =>
      qc.setQueryData<Interest[]>(qk.interests, (old) => old?.map((i) => (i.id === updated.id ? updated : i))),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.deleteInterest(id),
    onMutate: async (id) => {
      await qc.cancelQueries({ queryKey: qk.interests });
      const prev = qc.getQueryData<Interest[]>(qk.interests);
      qc.setQueryData<Interest[]>(qk.interests, (old) => old?.filter((i) => i.id !== id));
      return { prev };
    },
    onError: (err, _v, ctx) => {
      if (ctx?.prev) qc.setQueryData(qk.interests, ctx.prev);
      toast.error(`Couldn't delete: ${err.message}`);
    },
  });
  return { patch, remove };
}

export function InterestsPage() {
  const interests = useQuery({ queryKey: qk.interests, queryFn: api.interests });
  const suggest = useJobRunner("interests_suggest", {
    invalidate: [qk.interests],
    successMessage: "Suggestions updated",
  });
  const seed = useJobRunner("interests_seed", {
    invalidate: [qk.interests],
    successMessage: "Interests seeded from your library",
  });
  const [adding, setAdding] = useState(false);
  const claudeBlocked = useClaudeBlocked();

  const list = interests.data ?? [];
  const active = list.filter((i) => i.active);
  const suggestions = list.filter((i) => !i.active && i.source === "suggested");
  const paused = list.filter((i) => !i.active && i.source !== "suggested");

  return (
    <div className="page page-narrow">
      <header className="page-head">
        <div>
          <h1 className="page-title">Interests</h1>
          <p className="muted">What the daily brief looks for. Weights steer how much each topic counts.</p>
        </div>
        <div className="page-actions">
          {!claudeBlocked && (
            <button type="button" className="btn btn-sm" onClick={suggest.start} disabled={suggest.running}>
              {suggest.running ? <Spinner /> : <Icon name="sparkle" />} Suggest updates
            </button>
          )}
          <button type="button" className="btn btn-sm btn-primary" onClick={() => setAdding(true)} disabled={adding}>
            <Icon name="plus" /> Add
          </button>
        </div>
      </header>

      {claudeBlocked && list.length > 0 && (
        <ConnectClaude state={claudeBlocked} what="Suggested interests are written" />
      )}
      {suggest.running && <JobProgress job={suggest.job} label="Suggesting" />}
      {seed.running && <JobProgress job={seed.job} label="Seeding" />}
      {adding && <AddInterest onDone={() => setAdding(false)} />}

      {interests.isLoading ? (
        <SkeletonCards count={3} />
      ) : interests.isError ? (
        <ErrorBox error={interests.error} onRetry={() => interests.refetch()} />
      ) : list.length === 0 ? (
        <EmptyState icon="interests" title="No interests yet">
          {claudeBlocked ? (
            <>
              <p>Add your own with Add above.</p>
              <ConnectClaude state={claudeBlocked} what="Seeding them from your library is done" />
            </>
          ) : (
            <>
              <p>Seed them from your alphaXiv folders and reading history, or add your own.</p>
              <button type="button" className="btn btn-primary" onClick={seed.start} disabled={seed.running}>
                {seed.running ? <Spinner /> : <Icon name="sparkle" />} Seed from library
              </button>
            </>
          )}
        </EmptyState>
      ) : (
        <>
          {suggestions.length > 0 && (
            <section aria-labelledby="sugg-h" className="interest-group">
              <h2 id="sugg-h" className="section-title">
                Suggestions <span className="count">{suggestions.length}</span>
              </h2>
              <div className="stack">
                {suggestions.map((i) => (
                  <SuggestionCard key={i.id} interest={i} />
                ))}
              </div>
            </section>
          )}
          <section aria-labelledby="active-h" className="interest-group">
            <h2 id="active-h" className="section-title">
              Active <span className="count">{active.length}</span>
            </h2>
            {active.length === 0 ? (
              <p className="muted">No active interests — the brief will rely on your library alone.</p>
            ) : (
              <div className="stack">
                {active.map((i) => (
                  <InterestCard key={i.id} interest={i} />
                ))}
              </div>
            )}
          </section>
          {paused.length > 0 && (
            <section aria-labelledby="paused-h" className="interest-group">
              <h2 id="paused-h" className="section-title">
                Paused <span className="count">{paused.length}</span>
              </h2>
              <div className="stack">
                {paused.map((i) => (
                  <InterestCard key={i.id} interest={i} />
                ))}
              </div>
            </section>
          )}
        </>
      )}
    </div>
  );
}

function SuggestionCard({ interest: i }: { interest: Interest }) {
  const { patch, remove } = useInterestMutations();
  return (
    <article className="card interest-card suggestion">
      <div className="interest-head">
        <h3 className="interest-label">{i.label}</h3>
        <span className="pill">suggested</span>
      </div>
      {i.description && <p>{i.description}</p>}
      {i.rationale && (
        <p className="muted small">
          <Icon name="info" size={14} /> {i.rationale}
        </p>
      )}
      {i.keywords.length > 0 && (
        <div className="chips">
          {i.keywords.map((k) => (
            <span key={k} className="chip">
              {k}
            </span>
          ))}
        </div>
      )}
      <div className="card-actions">
        <button type="button" className="btn btn-primary btn-sm" onClick={() => patch.mutate({ id: i.id, p: { active: true } })}>
          <Icon name="check" /> Accept
        </button>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => remove.mutate(i.id)}>
          <Icon name="x" /> Dismiss
        </button>
      </div>
    </article>
  );
}

function InterestCard({ interest: i }: { interest: Interest }) {
  const { patch, remove } = useInterestMutations();
  const [label, setLabel] = useState(i.label);
  const [description, setDescription] = useState(i.description);
  const [weight, setWeight] = useState(i.weight);
  const weightTimer = useRef<number | undefined>(undefined);

  // Follow server-side changes (e.g. after a suggestion job).
  useEffect(() => setLabel(i.label), [i.label]);
  useEffect(() => setDescription(i.description), [i.description]);
  useEffect(() => setWeight(i.weight), [i.weight]);
  useEffect(() => () => window.clearTimeout(weightTimer.current), []);

  const save = (p: InterestPatch) => patch.mutate({ id: i.id, p });

  const onWeight = (v: number) => {
    setWeight(v);
    window.clearTimeout(weightTimer.current);
    weightTimer.current = window.setTimeout(() => save({ weight: v }), 400);
  };

  return (
    <article className={`card interest-card${i.active ? "" : " inactive"}`}>
      <div className="interest-head">
        <input
          className="interest-label-input"
          aria-label="Interest name"
          value={label}
          maxLength={120}
          onChange={(e) => setLabel(e.target.value)}
          onBlur={() => {
            const v = label.trim();
            if (!v) setLabel(i.label);
            else if (v !== i.label) save({ label: v });
          }}
          onKeyDown={(e) => e.key === "Enter" && (e.target as HTMLInputElement).blur()}
        />
        <span className="pill" title={i.rationale ?? undefined}>
          {SOURCE_LABEL[i.source]}
        </span>
        <button
          type="button"
          className="icon-btn"
          aria-label={`Delete ${i.label}`}
          title="Delete"
          onClick={() => window.confirm(`Delete the interest “${i.label}”?`) && remove.mutate(i.id)}
        >
          <Icon name="trash" />
        </button>
      </div>
      <textarea
        className="interest-desc"
        aria-label={`Description of ${i.label}`}
        placeholder="What exactly about this topic? (helps the brief judge relevance)"
        rows={2}
        value={description}
        onChange={(e) => setDescription(e.target.value)}
        onBlur={() => description !== i.description && save({ description })}
      />
      <ChipsInput
        label={`Keywords for ${i.label}`}
        value={i.keywords}
        placeholder="search keywords…"
        onChange={(keywords) => save({ keywords })}
      />
      <div className="interest-foot">
        <label className="weight">
          <span className="control-label">Weight</span>
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={weight}
            onChange={(e) => onWeight(Number(e.target.value))}
            aria-valuetext={`${Math.round(weight * 100)}%`}
          />
          <span className="tabular weight-value">{weight.toFixed(2)}</span>
        </label>
        <Switch checked={i.active} onChange={(active) => save({ active })} label="Active" />
      </div>
    </article>
  );
}

function AddInterest({ onDone }: { onDone: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [label, setLabel] = useState("");
  const [description, setDescription] = useState("");
  const [keywords, setKeywords] = useState<string[]>([]);
  const [weight, setWeight] = useState(0.7);
  const create = useMutation({
    mutationFn: () => api.createInterest({ label: label.trim(), description, keywords, weight, active: true }),
    onSuccess: (created) => {
      qc.setQueryData<Interest[]>(qk.interests, (old) => [created, ...(old ?? [])]);
      qc.invalidateQueries({ queryKey: qk.interests });
      toast.success(`Added “${created.label}”`);
      onDone();
    },
    onError: (err) => toast.error(`Couldn't add: ${err.message}`),
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (label.trim()) create.mutate();
  };
  return (
    <form className="card interest-card add-interest" onSubmit={submit}>
      <label className="field">
        <span>Topic</span>
        <input autoFocus value={label} maxLength={120} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. Process reward models" />
      </label>
      <label className="field">
        <span>Description</span>
        <textarea rows={2} value={description} onChange={(e) => setDescription(e.target.value)} placeholder="What aspect matters to you?" />
      </label>
      <div className="field">
        <span>Keywords</span>
        <ChipsInput label="Keywords" value={keywords} onChange={setKeywords} placeholder="PRM, step-level reward…" />
      </div>
      <label className="weight">
        <span className="control-label">Weight</span>
        <input type="range" min={0} max={1} step={0.05} value={weight} onChange={(e) => setWeight(Number(e.target.value))} />
        <span className="tabular weight-value">{weight.toFixed(2)}</span>
      </label>
      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={!label.trim() || create.isPending}>
          {create.isPending ? <Spinner /> : <Icon name="plus" />} Add interest
        </button>
        <button type="button" className="btn btn-ghost" onClick={onDone}>
          Cancel
        </button>
      </div>
    </form>
  );
}
