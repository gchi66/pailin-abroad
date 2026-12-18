# Supabase Cron with conditional Fly wake-ups

Supabase checks once a minute. Postgres queues an HTTP request only when there is
an eligible reminder, a due retry, or an Expo receipt to check. Expired leases and
pending rows are cleaned up in Postgres. Idle minutes do not call Fly. This reduces
unnecessary wake-ups; actual work and other traffic still incur normal resources.

No app build or Expo Update is required. The revised backend verifies a signed
request, so deploy it before activating this Cron job. The prior manual worker
commands and server-side bearer authentication remain compatible.

## Setup

1. Deploy the updated backend from backend/: `fly deploy`. Keep
   `NOTIFICATION_SEND_USER_IDS=71fbe21c-b92e-4336-acfe-5f9866b7fb1a` during testing.
   Sending still needs `NOTIFICATION_SENDING_ENABLED=true` for live tests.
2. In Supabase Vault create:
   - `notification_backend_url`: `https://backend-red-morning-4216.fly.dev`
   - `notification_cron_secret`: the SAME value stored in Fly as
     `NOTIFICATION_CRON_SECRET`. Do not generate a different value or commit it.
3. Run `supabase/notification_cron_setup.sql` in the Supabase SQL Editor. It creates
   the gate functions and installs/updates a **disabled** job. The job command
   initially targets only the test account above. It uses cron.schedule/alter_job,
   with no direct writes to cron.job. Reapplying the file disables the job again.
4. Enable account-restricted testing explicitly:

```sql
select cron.alter_job(job_id := jobid, active := true)
from cron.job where jobname = 'pailin-notification-worker';
```

Cron then runs on its own; no terminal or computer needs to stay open. The gate
checks the same 30-minute/local-midnight windows, active device/permission state,
slot completion conditions, enabled copy and existing delivery deduplication.
Full template selection and the final eligibility check remain in the backend.

## Verify

This check is read-only and does not send or wake Fly:

```sql
select public.notification_cron_has_work(
  array['71fbe21c-b92e-4336-acfe-5f9866b7fb1a'::uuid]
);
```

True means scoped work is currently due; false means no HTTP call is needed.
Restore your normal reminder times after testing. If a delivery already exists
for today's slot, changing its time will not bypass the one-per-slot limit.

For a one-off gated invocation, the following DOES call Fly if work is due and
can therefore send when the Fly sending flag is true:

```sql
select public.invoke_notification_worker_if_due(
  array['71fbe21c-b92e-4336-acfe-5f9866b7fb1a'::uuid]
);
```

It returns a pg_net request ID if it queued a call, or NULL if it did not.
In the dashboard check Cron run history, pg_net responses (HTTP 200 expected),
and notification_deliveries. A successful Cron run means SQL executed; the HTTP
response confirms backend invocation. Idle successful runs have no HTTP request.
Both platforms' provider receipt results remain in device_results on deliveries.

Cron signs the exact JSON body and timestamp with the shared secret. The backend
checks that signature and a five-minute freshness window. The pg_net queue holds
only this short-lived signature, not the raw Vault/Fly credential.

Pause automation before disabling sending on Fly to avoid redundant wake-ups:

```sql
select cron.alter_job(job_id := jobid, active := false)
from cron.job where jobname = 'pailin-notification-worker';
```

## Broad rollout

Keep BOTH restrictions until ready: Fly's account allowlist and the Cron command's
UUID array. Removing only the Fly allowlist does not broaden the database gate.

After restricted tests pass, remove Fly NOTIFICATION_SEND_USER_IDS and change the
Cron command deliberately to all users:

```sql
select cron.alter_job(
  job_id := jobid,
  command := 'select public.invoke_notification_worker_if_due(null::uuid[]);'
) from cron.job where jobname = 'pailin-notification-worker';
```

NULL explicitly means all users. An omitted argument or empty array means nobody.
The backend still requires eligible active devices, completion conditions,
configured slots and the global sending flag. Keep watching receipt failures and
queue latency; Supabase's database check is not an exactly-once provider guarantee.

## Local validation

The schema integration test uses local pg_cron/pg_net/Vault stubs in a disposable
notification_test database; it never makes network calls. It checks the disabled
job, idle no-op, account scope, slot windows/completion, retries, receipts, local
lease cleanup and signed request contents. Route tests cover valid/stale/invalid
signatures and body tampering. Live Supabase extensions and Fly processing still
need the restricted smoke test above after deployment.
