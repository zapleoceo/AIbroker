-- Did every client of the broker keep working after a deploy? Read-only report.
-- Usage and the list of clients: docs/runbooks/client-smoke.md
--   psql -v since='2026-01-31 12:00:00' ...   (UTC, the moment the new containers started)
-- A client is a project with traffic in the last 14 days. "since" columns at 0/0 mean the
-- client has sent nothing yet: not verified, check again later.

\echo '== requests by client and capability: 14-day success share vs since the deploy'
SELECT p.name AS client, u.capability,
       count(*) FILTER (WHERE u.status = 'ok') || '/' || count(*)                     AS ok_14d,
       count(*) FILTER (WHERE u.status = 'ok' AND u.created_at >= :'since'::timestamp)
         || '/' || count(*) FILTER (WHERE u.created_at >= :'since'::timestamp)        AS ok_since
  FROM usage_log u
  JOIN projects p ON p.id = u.project_id
 WHERE u.created_at > (now() AT TIME ZONE 'utc') - interval '14 days'
 GROUP BY 1, 2
 ORDER BY 1, 2;

\echo '== subscription runs by client: finished since the deploy'
SELECT p.name AS client, j.capability,
       count(*) FILTER (WHERE j.status = 'done' AND j.completed_at >= :'since'::timestamp) AS done_since,
       count(*) FILTER (WHERE j.status = 'error' AND j.completed_at >= :'since'::timestamp) AS error_since,
       count(*) FILTER (WHERE j.status = 'running') AS running_now
  FROM deep_jobs j
  JOIN projects p ON p.id = j.project_id
 WHERE j.capability LIKE 'agent:%' AND j.created_at > now() - interval '14 days'
 GROUP BY 1, 2
 ORDER BY 1, 2;
