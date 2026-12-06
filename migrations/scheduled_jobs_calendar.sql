-- League calendar columns on scheduled_jobs (services/league_events.py).
-- services/job_scheduler.ensure_schema adds these lazily on first use; this is
-- the same DDL for applying by hand. Safe to skip if the columns exist.
--   calendar_public    NULL = category default (games, postseason, FA, draft,
--                      recruiting, IFA, special events, season: shown;
--                      finance, admin: hidden); 1 = show; 0 = hide
--   calendar_title     overrides the projected label; {week} {subweek} {round} {year} {title}
--   calendar_category  overrides the job type's category
--   calendar_note      shown to users under the title
-- schedule_kind also accepts 'planned' (VARCHAR(16), no DDL needed): a date on
-- the calendar that the scheduler never fires; the admin runs it by hand.
ALTER TABLE scheduled_jobs
  ADD COLUMN calendar_public   TINYINT(1)   NULL,
  ADD COLUMN calendar_title    VARCHAR(160) NULL,
  ADD COLUMN calendar_category VARCHAR(32)  NULL,
  ADD COLUMN calendar_note     VARCHAR(500) NULL;
