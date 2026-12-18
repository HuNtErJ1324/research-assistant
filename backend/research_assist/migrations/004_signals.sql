-- Signals (interests / GitHub) additions.
-- accepted_at: when a suggested interest (source='suggested') was accepted by the user. Unaccepted
-- suggestions (accepted_at IS NULL) are replaced by the next 'interests_suggest' run; accepted ones are
-- kept even if the user later deactivates them.
ALTER TABLE interests ADD COLUMN accepted_at TEXT;
CREATE INDEX interests_source_idx ON interests(source, active);
