-- Zotero sync (docs/PROJECTS.md "Zotero sync").
CREATE TABLE zotero_collections (
  key        TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  parent_key TEXT,
  version    INTEGER NOT NULL DEFAULT 0,
  item_count INTEGER NOT NULL DEFAULT 0,
  synced_at  TEXT NOT NULL
);
-- One row per top-level Zotero item mirrored into papers.
CREATE TABLE zotero_items (
  item_key    TEXT PRIMARY KEY,
  paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  version     INTEGER NOT NULL,
  item_type   TEXT,
  collections TEXT NOT NULL DEFAULT '[]',      -- JSON list of collection keys
  synced_at   TEXT NOT NULL
);
CREATE INDEX zotero_items_paper_idx ON zotero_items(paper_id);
-- Pending writes to Zotero. Processed by the 'zotero_push' job (only with a write-enabled key).
CREATE TABLE zotero_outbox (
  id         INTEGER PRIMARY KEY,
  op         TEXT NOT NULL,                    -- add_to_collection|remove_from_collection|create_collection
  project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
  paper_id   TEXT REFERENCES papers(id) ON DELETE CASCADE,
  args       TEXT NOT NULL DEFAULT '{}',       -- JSON
  status     TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed','superseded')),
  attempts   INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX zotero_outbox_status_idx ON zotero_outbox(status, created_at);
ALTER TABLE projects ADD COLUMN zotero_collection_key TEXT;
