-- Brief additions.
-- replaced_at: set when a brief is regenerated on an item the user had given feedback. The item no longer
-- shows in the brief, but it stays in the paper's brief history and its feedback stays a learning signal
-- (brief context, interest suggestions). If the new brief picks the same paper, the row is reused and
-- replaced_at is cleared, so the reaction carries over.
ALTER TABLE brief_items ADD COLUMN replaced_at TEXT;
