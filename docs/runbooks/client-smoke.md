# Client smoke after a deploy

Owner rule (2026-12-12): after every deploy, check that each client of the broker still works.
No data may be lost and everything has to work after the restart.

## Clients

Projects with traffic in the 14 days before 2026-12-12. Refresh the list with the query below:
a new project with traffic belongs in this table.

| Client (project) | What it uses the broker for |
|---|---|
| `vera` | embeddings; chat and structured jobs (subscription-first on Codex); vision; transcription |
| `sim` | structured jobs; live voice (`/v1/live`); transcription; speech; image; video; Claude and Codex runs |
| `sniffer-bot` | `chat:sales`; Codex runs |
| `veranda` | structured jobs |

## Check

1. Health: `/healthz` and `/v1/health` answer 200, locally on the server and through
   `https://aib.zapleo.com/healthz`.
2. Note when the new containers started (UTC): `docker inspect -f '{{.Created}}' aibroker-api`.
3. Run the report with that time. It only reads:

   ```sh
   ssh <server> "docker exec -i -e PGOPTIONS='-c default_transaction_read_only=on' \
     aibroker-postgres psql -U aibroker aibroker -v since='<UTC time>'" < scripts/client_smoke.sql
   ```

4. For every client compare `ok_since` with `ok_14d`. The figures count attempts, not requests
   (a retried request is several rows), so some lanes are far below 100% on a normal day. A clearly
   worse share since the deploy is a regression: look at `docker logs aibroker-api` and roll back
   with a revert commit on `master`.
5. `0/0` means the client has not called yet. It is **not verified**: run the report again later
   and say so in the deploy report.

The report uses real client traffic, so it needs no client keys and spends no quota.
