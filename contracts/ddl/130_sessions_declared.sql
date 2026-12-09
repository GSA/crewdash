-- migration: sessions.attribution gains the value 'declared' (a run opened from
-- inside a `crewdash claude` session with `crewdash run open`: the claim file
-- spool/claims/<tag>.json names the run, and the session's OTel resource
-- attribute crew.session.tag names the session). The constraint of
-- 050_sessions.sql listed three values; a migration file is changed by
-- adding one, never by editing an applied file.
ALTER TABLE sessions DROP CONSTRAINT attribution_known;
ALTER TABLE sessions ADD CONSTRAINT attribution_known CHECK attribution IN ('resource', 'declared', 'cwd_window', 'unattributed');
