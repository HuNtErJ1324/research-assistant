-- Research Assist schema v1.
-- Conventions: timestamps are ISO-8601 UTC strings ("2026-12-08T19:40:00Z"); dates are "YYYY-MM-DD";
-- JSON columns hold JSON text and are named in comments. Owned by the core contract: modules that need
-- new columns add a new numbered migration file (002_<module>.sql), never edit this one.

-- ---------------------------------------------------------------------------------------------
-- Papers: one row per paper the app knows about (library, imports, brief suggestions, discoveries).
-- id is the canonical key:
--   * arXiv papers: the arXiv id without version ("2501.12948", or old-style "hep-th/9901001")
--   * private alphaXiv uploads: "ax:<uuid>" (alphaxiv_id holds the bare uuid)
--   * anything else: "url:<first 12 hex of sha1(url)>"
-- ---------------------------------------------------------------------------------------------
CREATE TABLE papers (
  id                  TEXT PRIMARY KEY,
  arxiv_id            TEXT UNIQUE,                 -- null for non-arXiv papers
  alphaxiv_id         TEXT,                        -- universal_paper_id as alphaXiv knows it
  title               TEXT NOT NULL,
  authors             TEXT NOT NULL DEFAULT '[]',  -- JSON list[str]
  abstract            TEXT NOT NULL DEFAULT '',
  published_date      TEXT,                        -- YYYY-MM-DD (first version)
  updated_date        TEXT,                        -- YYYY-MM-DD (latest version)
  categories          TEXT NOT NULL DEFAULT '[]',  -- JSON list[str], e.g. ["cs.LG","cs.CL"]
  orgs                TEXT NOT NULL DEFAULT '[]',  -- JSON list[str] (from alphaXiv discover results)
  url                 TEXT,                        -- landing page (alphaXiv abs page preferred)
  pdf_url             TEXT,
  source              TEXT NOT NULL CHECK (source IN ('alphaxiv','import','brief','discover','manual')),
  status              TEXT NOT NULL DEFAULT 'to_read'
                        CHECK (status IN ('inbox','to_read','reading','done','archived')),
  priority            INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 3),
  rating              INTEGER CHECK (rating BETWEEN 1 AND 5),
  tags                TEXT NOT NULL DEFAULT '[]',  -- JSON list[str], lowercase
  notes               TEXT NOT NULL DEFAULT '',    -- markdown, user-written
  overview            TEXT,                        -- alphaXiv AI report (markdown), cached on demand
  overview_fetched_at TEXT,
  est_minutes         INTEGER,                     -- estimated reading time for a careful read
  in_alphaxiv         INTEGER NOT NULL DEFAULT 0,  -- 1 if present in any alphaXiv folder at last sync
  remote_status       TEXT,                        -- status implied by alphaXiv default folders at last sync/push
  added_at            TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  status_changed_at   TEXT NOT NULL,
  started_at          TEXT,                        -- first time status became 'reading'
  finished_at         TEXT,                        -- last time status became 'done'
  metadata_fetched_at TEXT                         -- last successful arXiv metadata enrichment
);
CREATE INDEX papers_status_idx    ON papers(status, status_changed_at);
CREATE INDEX papers_added_idx     ON papers(added_at);
CREATE INDEX papers_published_idx ON papers(published_date);
CREATE INDEX papers_alphaxiv_idx  ON papers(alphaxiv_id);

-- Full-text index over papers (external content). Kept in sync by triggers below.
CREATE VIRTUAL TABLE papers_fts USING fts5(
  title, authors, abstract, notes, tags, overview,
  content='papers', content_rowid='rowid',
  tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER papers_ai AFTER INSERT ON papers BEGIN
  INSERT INTO papers_fts(rowid, title, authors, abstract, notes, tags, overview)
  VALUES (new.rowid, new.title, new.authors, new.abstract, new.notes, new.tags, coalesce(new.overview,''));
END;
CREATE TRIGGER papers_ad AFTER DELETE ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract, notes, tags, overview)
  VALUES ('delete', old.rowid, old.title, old.authors, old.abstract, old.notes, old.tags, coalesce(old.overview,''));
END;
CREATE TRIGGER papers_au AFTER UPDATE OF title, authors, abstract, notes, tags, overview ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract, notes, tags, overview)
  VALUES ('delete', old.rowid, old.title, old.authors, old.abstract, old.notes, old.tags, coalesce(old.overview,''));
  INSERT INTO papers_fts(rowid, title, authors, abstract, notes, tags, overview)
  VALUES (new.rowid, new.title, new.authors, new.abstract, new.notes, new.tags, coalesce(new.overview,''));
END;

-- Semantic search vectors (float32 little-endian, L2-normalised). Rebuilt when text_hash changes.
CREATE TABLE embeddings (
  paper_id   TEXT PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
  model      TEXT NOT NULL,
  dim        INTEGER NOT NULL,
  vector     BLOB NOT NULL,
  text_hash  TEXT NOT NULL,       -- sha1 of the text that was embedded (title + abstract)
  created_at TEXT NOT NULL
);

-- History of everything that happens to a paper (drives "recently read", feedback learning, audit).
CREATE TABLE paper_events (
  id         INTEGER PRIMARY KEY,
  paper_id   TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,       -- added|status|priority|rating|tags|notes|feedback|imported|opened
  from_value TEXT,
  to_value   TEXT,
  origin     TEXT NOT NULL,       -- ui|alphaxiv_sync|brief|import|system
  at         TEXT NOT NULL
);
CREATE INDEX paper_events_paper_idx ON paper_events(paper_id, at);
CREATE INDEX paper_events_at_idx    ON paper_events(at);

-- Mirror of the user's alphaXiv folders (bookmark collections).
CREATE TABLE folders (
  folder_id      TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  type           TEXT NOT NULL,   -- custom|default-to-read|default-reading|default-completed|default-publications|private-papers
  parent_id      TEXT,
  sharing_status TEXT,
  paper_count    INTEGER NOT NULL DEFAULT 0,
  synced_at      TEXT NOT NULL
);
CREATE TABLE paper_folders (
  paper_id  TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  folder_id TEXT NOT NULL REFERENCES folders(folder_id) ON DELETE CASCADE,
  PRIMARY KEY (paper_id, folder_id)
);
CREATE INDEX paper_folders_folder_idx ON paper_folders(folder_id);

-- Pending writes to alphaXiv (two-way sync). Processed by the 'alphaxiv_outbox' job.
CREATE TABLE alphaxiv_outbox (
  id         INTEGER PRIMARY KEY,
  op         TEXT NOT NULL,       -- set_status|add_to_folder|remove_from_folder
  paper_id   TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  args       TEXT NOT NULL DEFAULT '{}',  -- JSON, e.g. {"status":"reading"} or {"folder_id":"..."}
  status     TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed','superseded')),
  attempts   INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX alphaxiv_outbox_status_idx ON alphaxiv_outbox(status, created_at);

-- Research interests that steer the daily brief.
CREATE TABLE interests (
  id          INTEGER PRIMARY KEY,
  label       TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  keywords    TEXT NOT NULL DEFAULT '[]',   -- JSON list[str]: search terms for alphaXiv discover_papers
  weight      REAL NOT NULL DEFAULT 0.7 CHECK (weight >= 0 AND weight <= 1),
  source      TEXT NOT NULL CHECK (source IN ('library','github','manual','suggested')),
  active      INTEGER NOT NULL DEFAULT 1,
  rationale   TEXT,                         -- why it was suggested (for source='suggested')
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

-- GitHub projects the user is actively working on (signals for the brief).
CREATE TABLE github_projects (
  full_name        TEXT PRIMARY KEY,        -- "owner/repo"
  description      TEXT NOT NULL DEFAULT '',
  language         TEXT,
  topics           TEXT NOT NULL DEFAULT '[]',  -- JSON list[str]
  html_url         TEXT NOT NULL,
  private          INTEGER NOT NULL DEFAULT 0,
  is_starred_only  INTEGER NOT NULL DEFAULT 0,  -- 1 = user starred it but doesn't work on it
  pushed_at        TEXT,
  last_activity_at TEXT,                        -- user's own latest activity (push/PR/issue)
  activity         TEXT NOT NULL DEFAULT '[]',  -- JSON list[{kind, text, at}] recent commits/PR titles
  readme_excerpt   TEXT NOT NULL DEFAULT '',
  summary          TEXT,                        -- LLM summary: what it is + current focus
  keywords         TEXT NOT NULL DEFAULT '[]',  -- JSON list[str] research keywords
  included         INTEGER NOT NULL DEFAULT 1,  -- user toggle: use as a brief signal
  updated_at       TEXT NOT NULL
);

-- Daily briefs.
CREATE TABLE briefs (
  id          INTEGER PRIMARY KEY,
  date        TEXT NOT NULL UNIQUE,     -- YYYY-MM-DD in the configured timezone
  status      TEXT NOT NULL CHECK (status IN ('running','ready','failed')),
  kind        TEXT NOT NULL DEFAULT 'ai' CHECK (kind IN ('ai','fallback')),
  model       TEXT,
  headline    TEXT,
  intro_md    TEXT,
  nudges      TEXT NOT NULL DEFAULT '[]',   -- JSON list[str]
  content     TEXT,                         -- JSON: raw structured output from the agent
  markdown    TEXT,                         -- rendered brief (feed / export)
  error       TEXT,
  cost_usd    REAL,
  duration_ms INTEGER,
  job_id      INTEGER,
  created_at  TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE brief_items (
  id          INTEGER PRIMARY KEY,
  brief_id    INTEGER NOT NULL REFERENCES briefs(id) ON DELETE CASCADE,
  paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  section     TEXT NOT NULL CHECK (section IN ('focus','skim','new')),
  rank        INTEGER NOT NULL,
  reason      TEXT NOT NULL,
  takeaways   TEXT NOT NULL DEFAULT '[]',   -- JSON list[str]
  connects_to TEXT NOT NULL DEFAULT '[]',   -- JSON list[str]: interest labels / repo names
  est_minutes INTEGER,
  feedback    TEXT CHECK (feedback IN ('up','down','saved','dismissed')),
  feedback_at TEXT
);
CREATE INDEX brief_items_brief_idx ON brief_items(brief_id, section, rank);
CREATE INDEX brief_items_paper_idx ON brief_items(paper_id);

-- Questions asked about a paper ("Ask this paper") and their answers.
CREATE TABLE paper_qa (
  id         INTEGER PRIMARY KEY,
  paper_id   TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  question   TEXT NOT NULL,
  answer_md  TEXT,
  status     TEXT NOT NULL CHECK (status IN ('running','ready','failed')),
  error      TEXT,
  model      TEXT,
  job_id     INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX paper_qa_paper_idx ON paper_qa(paper_id, created_at);

-- Background jobs (sync, enrichment, brief, ...). See jobs.py.
CREATE TABLE jobs (
  id          INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('queued','running','succeeded','failed')),
  trigger     TEXT NOT NULL DEFAULT 'manual',   -- manual|schedule|startup|chain
  args        TEXT NOT NULL DEFAULT '{}',       -- JSON
  progress    TEXT,                             -- latest human-readable progress line
  log         TEXT NOT NULL DEFAULT '',         -- appended lines
  result      TEXT,                             -- JSON
  error       TEXT,
  created_at  TEXT NOT NULL,
  started_at  TEXT,
  finished_at TEXT
);
CREATE INDEX jobs_kind_idx ON jobs(kind, created_at);

-- Short-lived cache for alphaXiv discovery calls (feeds, searches). Key is caller-defined.
CREATE TABLE discover_cache (
  key        TEXT PRIMARY KEY,
  payload    TEXT NOT NULL,   -- JSON
  created_at TEXT NOT NULL
);

-- User-editable settings (see models.AppSettings for keys and defaults).
CREATE TABLE settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL         -- JSON
);
