-- Research projects, their GitHub repos and papers, and BibTeX fields on papers (docs/PROJECTS.md).
CREATE TABLE projects (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL,
  slug         TEXT NOT NULL UNIQUE,          -- from name; .bib filename
  description  TEXT NOT NULL DEFAULT '',      -- markdown: goal, research questions, current angle
  status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','archived')),
  use_in_brief INTEGER NOT NULL DEFAULT 1,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE TABLE project_repos (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  full_name  TEXT NOT NULL COLLATE NOCASE,    -- "owner/repo"
  added_at   TEXT NOT NULL,
  PRIMARY KEY (project_id, full_name)
);
CREATE TABLE project_papers (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  paper_id   TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  role       TEXT NOT NULL DEFAULT 'cite' CHECK (role IN ('cite','related')),
  note       TEXT NOT NULL DEFAULT '',
  added_at   TEXT NOT NULL,
  PRIMARY KEY (project_id, paper_id)
);
CREATE INDEX project_papers_paper_idx ON project_papers(paper_id);

ALTER TABLE papers ADD COLUMN cite_key TEXT;        -- stable once assigned; unique (index below)
ALTER TABLE papers ADD COLUMN bibtex TEXT;          -- entry used for export; its key always equals cite_key
ALTER TABLE papers ADD COLUMN bibtex_source TEXT;   -- dblp|arxiv|generated|imported|zotero|user
ALTER TABLE papers ADD COLUMN venue TEXT;           -- e.g. "NeurIPS 2025" when known
ALTER TABLE papers ADD COLUMN doi TEXT;
CREATE UNIQUE INDEX papers_cite_key_idx ON papers(cite_key) WHERE cite_key IS NOT NULL;
