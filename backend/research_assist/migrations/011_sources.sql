-- Annotations, full text, documents and their sources (docs/SOURCES.md).

-- Highlights and notes the user made on papers in Zotero or alphaXiv (mirrors; read-only here).
CREATE TABLE paper_annotations (
  id          INTEGER PRIMARY KEY,
  paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  source      TEXT NOT NULL CHECK (source IN ('zotero','alphaxiv')),
  external_id TEXT NOT NULL,              -- Zotero item key | alphaXiv: hash of the highlight
  kind        TEXT NOT NULL CHECK (kind IN ('note','highlight')),
  text        TEXT NOT NULL DEFAULT '',   -- highlighted passage, or the note itself (plain text)
  comment     TEXT NOT NULL DEFAULT '',   -- the user's note on a highlight
  color       TEXT,                       -- '#ffd400'
  location    TEXT,                       -- 'p. 4', 'abstract', 'overview'
  created_at  TEXT,
  updated_at  TEXT,
  synced_at   TEXT NOT NULL,
  UNIQUE (source, external_id)
);
CREATE INDEX paper_annotations_paper_idx ON paper_annotations(paper_id);

-- Zotero attachments of mirrored items (stored PDFs feed the full text; annotations hang off them).
CREATE TABLE zotero_attachments (
  key          TEXT PRIMARY KEY,
  parent_key   TEXT,                      -- top-level item key; NULL for a standalone attachment
  content_type TEXT,
  link_mode    TEXT,                      -- imported_file|imported_url|linked_file|linked_url
  filename     TEXT,
  md5          TEXT,
  version      INTEGER NOT NULL DEFAULT 0,
  synced_at    TEXT NOT NULL
);
CREATE INDEX zotero_attachments_parent_idx ON zotero_attachments(parent_key);

-- Places documents are pulled from: a Google Drive folder/file or a git repository.
CREATE TABLE doc_sources (
  id           INTEGER PRIMARY KEY,
  kind         TEXT NOT NULL CHECK (kind IN ('gdrive','git')),
  ref          TEXT NOT NULL,             -- gdrive: folder or file id; git: clone URL without credentials
  name         TEXT NOT NULL,
  project_id   INTEGER REFERENCES projects(id) ON DELETE SET NULL,
  options      TEXT NOT NULL DEFAULT '{}',-- JSON: gdrive {is_folder}; git {branch?, include?: [globs]}
  enabled      INTEGER NOT NULL DEFAULT 1,
  state        TEXT NOT NULL DEFAULT '{}',-- JSON sync state (git commit, ...)
  last_sync_at TEXT,
  last_status  TEXT,                      -- succeeded|failed
  last_error   TEXT,
  created_at   TEXT NOT NULL,
  UNIQUE (kind, ref)
);

-- Research documents: notes written here (by the user or an agent) and files pulled from sources.
CREATE TABLE documents (
  id          INTEGER PRIMARY KEY,
  kind        TEXT NOT NULL CHECK (kind IN ('note','gdoc','latex','file','zotero_note')),
  source_id   INTEGER REFERENCES doc_sources(id) ON DELETE CASCADE,
  external_id TEXT,                       -- Drive file id | path in the repo | Zotero note key
  title       TEXT NOT NULL,
  body        TEXT NOT NULL DEFAULT '',
  format      TEXT NOT NULL DEFAULT 'markdown' CHECK (format IN ('markdown','text','latex','bibtex')),
  url         TEXT,
  project_id  INTEGER REFERENCES projects(id) ON DELETE SET NULL,
  origin      TEXT NOT NULL DEFAULT 'ui', -- ui|mcp|gdrive|git|zotero
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  modified_at TEXT                        -- the source's own modification time
);
CREATE UNIQUE INDEX documents_source_file_idx ON documents(source_id, external_id) WHERE source_id IS NOT NULL;
CREATE UNIQUE INDEX documents_zotero_note_idx ON documents(external_id) WHERE kind = 'zotero_note';
CREATE INDEX documents_project_idx ON documents(project_id);
CREATE INDEX documents_updated_idx ON documents(updated_at);

CREATE VIRTUAL TABLE documents_fts USING fts5(
  title, body,
  content='documents', content_rowid='id',
  tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER documents_ai AFTER INSERT ON documents BEGIN
  INSERT INTO documents_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER documents_ad AFTER DELETE ON documents BEGIN
  INSERT INTO documents_fts(documents_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER documents_au AFTER UPDATE OF title, body ON documents BEGIN
  INSERT INTO documents_fts(documents_fts, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
  INSERT INTO documents_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

CREATE TABLE document_papers (
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  relation    TEXT NOT NULL DEFAULT 'about' CHECK (relation IN ('about','cites')),
  PRIMARY KEY (document_id, paper_id)
);
CREATE INDEX document_papers_paper_idx ON document_papers(paper_id);

-- Full text of papers: one row per paper the fulltext job has tried.
CREATE TABLE paper_texts (
  paper_id   TEXT PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
  status     TEXT NOT NULL CHECK (status IN ('ready','failed','unavailable')),
  source     TEXT,                        -- arxiv|zotero
  pages      INTEGER,
  chars      INTEGER,
  error      TEXT,
  attempts   INTEGER NOT NULL DEFAULT 0,
  fetched_at TEXT NOT NULL
);

-- Passages: chunks of paper full texts and of documents (passage search + semantic vectors).
CREATE TABLE chunks (
  id          INTEGER PRIMARY KEY,
  paper_id    TEXT REFERENCES papers(id) ON DELETE CASCADE,
  document_id INTEGER REFERENCES documents(id) ON DELETE CASCADE,
  seq         INTEGER NOT NULL,           -- order within the paper / document
  page        INTEGER,                    -- 1-based PDF page (papers)
  text        TEXT NOT NULL,
  vector      BLOB,                       -- float32 little-endian, L2-normalised; NULL until embedded
  CHECK ((paper_id IS NULL) != (document_id IS NULL))
);
CREATE INDEX chunks_paper_idx ON chunks(paper_id, seq);
CREATE INDEX chunks_document_idx ON chunks(document_id, seq);
CREATE INDEX chunks_unembedded_idx ON chunks(id) WHERE vector IS NULL;

CREATE VIRTUAL TABLE chunks_fts USING fts5(
  text,
  content='chunks', content_rowid='id',
  tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER chunks_au AFTER UPDATE OF text ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
  INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;

-- Annotations become part of paper search: papers.annotations (plain text of every highlight and note,
-- kept by annotations.refresh_paper_text) is a 7th papers_fts column.
ALTER TABLE papers ADD COLUMN annotations TEXT NOT NULL DEFAULT '';

DROP TRIGGER papers_ai;
DROP TRIGGER papers_ad;
DROP TRIGGER papers_au;
DROP TABLE papers_fts;
CREATE VIRTUAL TABLE papers_fts USING fts5(
  title, authors, abstract, notes, tags, overview, annotations,
  content='papers', content_rowid='rowid',
  tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER papers_ai AFTER INSERT ON papers BEGIN
  INSERT INTO papers_fts(rowid, title, authors, abstract, notes, tags, overview, annotations)
  VALUES (new.rowid, new.title, new.authors, new.abstract, new.notes, new.tags, coalesce(new.overview,''),
          new.annotations);
END;
CREATE TRIGGER papers_ad AFTER DELETE ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract, notes, tags, overview, annotations)
  VALUES ('delete', old.rowid, old.title, old.authors, old.abstract, old.notes, old.tags, coalesce(old.overview,''),
          old.annotations);
END;
CREATE TRIGGER papers_au AFTER UPDATE OF title, authors, abstract, notes, tags, overview, annotations ON papers BEGIN
  INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract, notes, tags, overview, annotations)
  VALUES ('delete', old.rowid, old.title, old.authors, old.abstract, old.notes, old.tags, coalesce(old.overview,''),
          old.annotations);
  INSERT INTO papers_fts(rowid, title, authors, abstract, notes, tags, overview, annotations)
  VALUES (new.rowid, new.title, new.authors, new.abstract, new.notes, new.tags, coalesce(new.overview,''),
          new.annotations);
END;
INSERT INTO papers_fts(papers_fts) VALUES ('rebuild');
