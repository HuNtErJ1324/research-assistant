import type {
  AnnotationSource,
  BriefSection,
  DocSourceKind,
  DocumentKind,
  Feedback,
  PaperStatus,
  ProjectRole,
  ProjectStatus,
} from "../api/types";

export const STATUS_LABEL: Record<PaperStatus, string> = {
  inbox: "Inbox",
  to_read: "To read",
  reading: "Reading",
  done: "Done",
  archived: "Archived",
};

/** Order used by status menus and the 1-5 keyboard shortcuts in the library. */
export const STATUS_KEYS: PaperStatus[] = ["to_read", "reading", "done", "archived", "inbox"];
export const STATUS_MENU: PaperStatus[] = ["inbox", "to_read", "reading", "done", "archived"];

export const PRIORITY_LABEL = ["None", "Low", "Medium", "High"] as const;

export const SECTION_LABEL: Record<BriefSection, string> = {
  focus: "Focus",
  skim: "Quick reads",
  new: "New this week",
};

export const FEEDBACK_LABEL: Record<Feedback, string> = {
  up: "Liked",
  down: "Not for me",
  saved: "Saved",
  dismissed: "Dismissed",
};

const DAY_MS = 86_400_000;

/** Parse "YYYY-MM-DD" as a local calendar date, anything else via Date. */
export function parseDate(value: string): Date {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (m) return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return new Date(value);
}

/** "Dec 5" this year, "Dec 5, 2025" otherwise. */
export function fmtDate(value: string | null | undefined): string {
  if (!value) return "";
  const d = parseDate(value);
  if (Number.isNaN(d.getTime())) return value;
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
  });
}

/** "Monday, December 8" for brief headings. */
export function fmtLongDate(value: string): string {
  const d = parseDate(value);
  if (Number.isNaN(d.getTime())) return value;
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString(undefined, {
    weekday: "long",
    month: "long",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
  });
}

export function fmtDateTime(value: string | null | undefined): string {
  if (!value) return "";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

/** "just now", "5 min ago", "3 h ago", "yesterday", "4 days ago", else a date; also "in 2 h". */
export function relTime(value: string | null | undefined, now = Date.now()): string {
  if (!value) return "never";
  const t = new Date(value).getTime();
  if (Number.isNaN(t)) return value;
  const diff = now - t;
  const abs = Math.abs(diff);
  const future = diff < 0;
  const fmt = (n: number, unit: string) => (future ? `in ${n} ${unit}` : `${n} ${unit} ago`);
  if (abs < 45_000) return future ? "in a moment" : "just now";
  if (abs < 3_600_000) return fmt(Math.round(abs / 60_000), "min");
  if (abs < DAY_MS) return fmt(Math.round(abs / 3_600_000), "h");
  if (abs < 2 * DAY_MS) return future ? "tomorrow" : "yesterday";
  if (abs < 14 * DAY_MS) return fmt(Math.round(abs / DAY_MS), "days");
  return fmtDate(value);
}

/** When the next scheduled brief runs; a slot already in the past means it is due now. */
export function nextBriefLabel(value: string, now = Date.now()): string {
  return new Date(value).getTime() <= now ? "due now" : relTime(value, now);
}

export function fmtDuration(ms: number | null | undefined): string {
  if (ms == null || ms < 0) return "";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function jobDuration(start: string | null, end: string | null): string {
  if (!start) return "";
  const a = new Date(start).getTime();
  const b = end ? new Date(end).getTime() : Date.now();
  return fmtDuration(b - a);
}

/** "Ada Lovelace, Alan Turing, Grace Hopper et al." */
export function authorsShort(authors: string[], max = 3): string {
  if (!authors.length) return "";
  if (authors.length <= max) return authors.join(", ");
  return `${authors.slice(0, max).join(", ")} et al.`;
}

export function pluralize(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

export function arxivAbsUrl(arxivId: string | null): string | null {
  return arxivId ? `https://arxiv.org/abs/${arxivId}` : null;
}

export function alphaxivUrl(paper: { url: string | null; arxiv_id: string | null }): string | null {
  if (paper.url && paper.url.includes("alphaxiv.org")) return paper.url;
  if (paper.arxiv_id) return `https://www.alphaxiv.org/abs/${paper.arxiv_id}`;
  return paper.url;
}

export function pdfUrl(paper: { pdf_url: string | null; arxiv_id: string | null }): string | null {
  return paper.pdf_url ?? (paper.arxiv_id ? `https://arxiv.org/pdf/${paper.arxiv_id}` : null);
}

/** Today's date as YYYY-MM-DD in the browser's timezone. */
export function todayIso(): string {
  const d = new Date();
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** Split free text into tags/keywords: commas or newlines separate entries. */
export function splitList(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export const JOB_LABEL: Record<string, string> = {
  alphaxiv_sync: "Syncing alphaXiv",
  alphaxiv_outbox: "Pushing to alphaXiv",
  enrich: "Fetching arXiv metadata",
  embed: "Indexing for search",
  github_refresh: "Refreshing GitHub",
  interests_seed: "Seeding interests",
  interests_suggest: "Suggesting interests",
  brief: "Writing the brief",
  maintenance: "Maintenance",
  zotero_sync: "Syncing Zotero",
  zotero_push: "Pushing to Zotero",
  bibtex_fill: "Resolving BibTeX",
  fulltext: "Fetching full texts",
  passages_embed: "Indexing passages",
  alphaxiv_notes_sync: "Syncing alphaXiv notes",
  sources_sync: "Syncing sources",
};

export const jobLabel = (kind: string) => JOB_LABEL[kind] ?? kind.replace(/_/g, " ");

// ---------------------------------------------------------------------------------------------
// Research projects & BibTeX
// ---------------------------------------------------------------------------------------------
export const PROJECT_STATUS_LABEL: Record<ProjectStatus, string> = {
  active: "Active",
  paused: "Paused",
  archived: "Archived",
};

export const ROLE_LABEL: Record<ProjectRole, string> = { cite: "Cite", related: "Related" };

export const BIBTEX_SOURCE_LABEL: Record<string, string> = {
  dblp: "DBLP (published version)",
  arxiv: "arXiv",
  generated: "generated from metadata",
  imported: "imported BibTeX",
  zotero: "Zotero",
  user: "edited by you",
};

/** Same pattern the server validates cite keys with (models.PaperBibtexUpdate). */
export const CITE_KEY_RE = /^[A-Za-z0-9_:.\-]{1,100}$/;

/** "\cite{a,b,c}" for LaTeX. */
export function citeCommand(keys: string[]): string {
  return `\\cite{${keys.join(",")}}`;
}

/** Year from "YYYY-MM-DD" (or any string starting with a year). */
export function yearOf(date: string | null | undefined): string | null {
  const m = date ? /^(\d{4})/.exec(date) : null;
  return m ? m[1] : null;
}

/** Rough plain-text version of a markdown snippet (for one-line previews). */
export function plainText(md: string): string {
  return md
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/[#>*_`~]+/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** "owner/repo" from "owner/repo", "github.com/owner/repo" or a full GitHub URL; null if neither. */
export function parseRepo(text: string): string | null {
  const t = text.trim().replace(/\.git$/, "").replace(/\/+$/, "");
  const url = /^(?:https?:\/\/)?(?:www\.)?github\.com\/([\w.-]+)\/([\w.-]+)(?:[/?#].*)?$/i.exec(t);
  if (url) return `${url[1]}/${url[2]}`;
  const bare = /^([\w.-]+)\/([\w.-]+)$/.exec(t);
  return bare ? `${bare[1]}/${bare[2]}` : null;
}

// ---------------------------------------------------------------------------------------------
// Documents, sources, annotations (docs/SOURCES.md)
// ---------------------------------------------------------------------------------------------
export const DOC_KIND_LABEL: Record<DocumentKind, string> = {
  note: "Note",
  gdoc: "Google Doc",
  latex: "LaTeX",
  file: "File",
  zotero_note: "Zotero note",
};

/** Filter chips on /notes, in display order. */
export const DOC_KIND_FILTERS: { kind: DocumentKind; label: string }[] = [
  { kind: "note", label: "Notes" },
  { kind: "gdoc", label: "Google Docs" },
  { kind: "latex", label: "LaTeX" },
  { kind: "file", label: "Files" },
  { kind: "zotero_note", label: "Zotero notes" },
];

export const SOURCE_KIND_LABEL: Record<DocSourceKind, string> = { gdrive: "Google Drive", git: "Git" };

export const ANNOTATION_SOURCE_LABEL: Record<AnnotationSource, string> = { zotero: "Zotero", alphaxiv: "alphaXiv" };

/** A CSS colour from annotation data, or null when it isn't a plain hex colour (never inject anything else). */
export function safeColor(color: string | null | undefined): string | null {
  return color && /^#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(color.trim()) ? color.trim() : null;
}

/** First `max` characters of plain text, cut at a word boundary. */
export function truncate(text: string, max: number): string {
  const t = text.replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  const cut = t.slice(0, max - 1);
  const sp = cut.lastIndexOf(" ");
  return `${(sp > max * 0.6 ? cut.slice(0, sp) : cut).trimEnd()}…`;
}

/** The note title the server will store (whitespace collapsed, like the backend's " ".join(s.split())). */
export function normalizeTitle(title: string): string {
  return title.split(/\s+/).filter(Boolean).join(" ");
}

/** Looks like a Google Drive / Docs link or a bare Drive file or folder id. */
export function driveRefOk(text: string): boolean {
  const t = text.trim();
  if (/^https?:\/\/(drive|docs)\.google\.com\//i.test(t)) return true;
  return /^[\w-]{15,}$/.test(t);
}

/** A git remote we can clone: https URL (GitHub, Overleaf, …) or scp-style git@host:path. */
export function gitUrlOk(text: string): boolean {
  const t = text.trim();
  return /^https?:\/\/[^\s/]+\/\S+$/i.test(t) || /^git@[^\s:]+:\S+$/.test(t);
}

/** True for an Overleaf git URL (needs a token). */
export const isOverleaf = (url: string) => /(^|\/\/|@)(git\.)?overleaf\.com/i.test(url.trim());
/** True for github.com remotes (cloned with the server's gh login). */
export const isGithub = (url: string) => /(^|\/\/|@)(www\.)?github\.com[/:]/i.test(url.trim());
