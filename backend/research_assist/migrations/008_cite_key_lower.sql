-- Cite-key lookups are case-insensitive (biber treats case-only differences as clashes); index them so
-- collision checks stay fast with thousands of papers (e.g. a first Zotero sync).
CREATE INDEX papers_cite_key_lower_idx ON papers(lower(cite_key));
