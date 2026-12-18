import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { api } from "../api/client";
import { qk, useSettings, useTags } from "../api/queries";
import type { ImportResult, PaperStatus, PaperSummary } from "../api/types";
import { Icon, Spinner } from "../components/Icon";
import { PaperLink } from "../components/PaperNav";
import { useToast } from "../components/Toast";
import { ChipsInput, ErrorBox, StatusPill, Switch } from "../components/ui";
import { authorsShort, STATUS_LABEL, STATUS_MENU } from "../lib/format";
import { useElapsed } from "../lib/hooks";

const PLACEHOLDER = `One per line — any mix of:
2501.12948
https://arxiv.org/abs/2402.03300v3
https://www.alphaxiv.org/abs/2612.08461
DeepSeekMath: Pushing the Limits of Mathematical Reasoning
…or paste a BibTeX file.`;

export function ImportPage() {
  const qc = useQueryClient();
  const toast = useToast();
  const settings = useSettings();
  const tags = useTags();
  const [text, setText] = useState("");
  const [status, setStatus] = useState<PaperStatus>("to_read");
  const [importTags, setImportTags] = useState<string[]>([]);
  const [push, setPush] = useState(true);
  const [result, setResult] = useState<ImportResult | null>(null);

  const run = useMutation({
    mutationFn: () => api.importRefs({ text, status, tags: importTags, push_to_alphaxiv: push }),
    onSuccess: (r) => {
      setResult(r);
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: qk.tags });
      qc.invalidateQueries({ queryKey: qk.status });
      toast.success(`Imported ${r.added.length} new, ${r.existing.length} already there, ${r.unresolved.length} unresolved`);
    },
  });
  const elapsed = useElapsed(run.isPending);
  const lines = text.split("\n").filter((l) => l.trim()).length;
  const twoWay = settings.data?.alphaxiv_two_way_sync ?? true;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (text.trim()) run.mutate();
  };

  return (
    <div className="page page-narrow">
      <header className="page-head">
        <div>
          <h1 className="page-title">Import</h1>
          <p className="muted">Add many papers at once from ids, links, titles or BibTeX.</p>
        </div>
      </header>

      <form className="card import-form" onSubmit={submit}>
        <label className="field">
          <span>References</span>
          <textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={10}
            placeholder={PLACEHOLDER}
            spellCheck={false}
            className="mono"
          />
        </label>
        <div className="form-row">
          <label className="field">
            <span>Add as</span>
            <select value={status} onChange={(e) => setStatus(e.target.value as PaperStatus)}>
              {STATUS_MENU.map((s) => (
                <option key={s} value={s}>
                  {STATUS_LABEL[s]}
                </option>
              ))}
            </select>
          </label>
          <div className="field grow">
            <span>Tags</span>
            <ChipsInput
              label="Tags for imported papers"
              value={importTags}
              onChange={setImportTags}
              placeholder="e.g. rl, reading-group"
              suggestions={(tags.data ?? []).map((t) => t.tag)}
              normalize={(s) => s.trim().toLowerCase().replace(/^#/, "")}
            />
          </div>
        </div>
        <Switch
          checked={push && twoWay}
          disabled={!twoWay}
          onChange={setPush}
          label="Also save to alphaXiv"
          description={
            twoWay
              ? "Adds the papers to your alphaXiv folders (matching their status)."
              : "Two-way sync is off in Settings, so nothing is written to alphaXiv."
          }
        />
        <div className="form-actions">
          <button type="submit" className="btn btn-primary" disabled={!text.trim() || run.isPending}>
            {run.isPending ? <Spinner /> : <Icon name="import" />} Import {lines > 0 ? `${lines} line${lines === 1 ? "" : "s"}` : ""}
          </button>
          {run.isPending && (
            <span className="muted small" role="status">
              Resolving references… {elapsed}s (arXiv lookups are rate-limited; large lists take a while)
            </span>
          )}
        </div>
      </form>

      {run.isError && <ErrorBox error={run.error} onRetry={() => run.mutate()} />}

      {result && (
        <section className="import-result" aria-label="Import results">
          <ResultGroup title="Added" papers={result.added} empty="Nothing new." />
          <ResultGroup title="Already in library" papers={result.existing} empty="None." />
          <div className="card">
            <h2 className="section-title">
              Unresolved <span className="count">{result.unresolved.length}</span>
            </h2>
            {result.unresolved.length === 0 ? (
              <p className="muted">Everything was recognised.</p>
            ) : (
              <ul className="unresolved">
                {result.unresolved.map((u, i) => (
                  <li key={i}>
                    <code>{u.line}</code>
                    <span className="muted small">{u.reason}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      )}
    </div>
  );
}

function ResultGroup({ title, papers, empty }: { title: string; papers: PaperSummary[]; empty: string }) {
  return (
    <div className="card">
      <h2 className="section-title">
        {title} <span className="count">{papers.length}</span>
      </h2>
      {papers.length === 0 ? (
        <p className="muted">{empty}</p>
      ) : (
        <ul className="compact-list">
          {papers.map((p) => (
            <li key={p.id}>
              <PaperLink id={p.id} className="paper-title-sm">
                {p.title}
              </PaperLink>
              <span className="muted small">{authorsShort(p.authors, 2)}</span>
              <StatusPill status={p.status} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
