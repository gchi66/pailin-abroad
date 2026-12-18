# Backend reminder scheduling and delivery

There is no in-app reminder settings UI or client preference-write API. The
published device-registration code is sufficient; no additional Expo Update is
required for this scheduler. Users turn notifications off in iOS/Android settings.
Source implementation does not activate production scheduling automatically.

## Behavior

- Both backend slots default on: lunchtime at 12:00 and evening at 20:00. The
  default-on migration also enables existing default-off rows. Reminder flags and
  times remain private backend configuration, with no authenticated client writes.
  Administrators can pause/change slots through the service role. Registration
  preserves those values and updates app language and IANA timezone only.
- Only active installations with granted/provisional OS permission are targeted.
  OS settings can immediately suppress notifications; the backend learns about a
  permission change when the app next synchronizes. No migration grants OS
  permission or bypasses it. Signing out deactivates that installation.
- Times follow the IANA timezone uploaded by the app. Travel changes take effect
  when the app next runs. The sender uses the same challenge_date lookup as the
  status API and the same users.daily_streak/last_checkin_date cache as the streak
  API. A lesson or challenge can earn the shared streak; no new streak exists.
- Lunch skips an already-earned streak; evening skips a completed challenge.
  One delivery per user/local date/slot. Slots remain due for 30 minutes, capped
  at local midnight; missed windows are not backfilled. Provider expiration also
  prevents late delivery. Planning and dispatch both use Postgres timezone logic
  for DST, including nonexistent and repeated local times.
- Eligible groups use priority DESC, group_key ASC. Rotation avoids yesterday's
  and today's selected keys where alternatives exist. Milestones outrank designated
  challenge inactivity and standard copy. Inactivity requires prior challenge
  completion; lessons can preserve a streak during challenge inactivity.
- Saved app language selects Thai/English. Missing Thai pairs fall back completely
  to English. Deliveries store rendered copy, stable template key and group.
  Eligibility, backend flags, schedule, timezone and devices are checked before
  dispatch. If the audience changes after enqueue, the stale snapshot is skipped.
  An activity/logout after the final check cannot recall an accepted provider send.
- Per-device attempts are saved before sending. A 120-second claim lease prevents
  concurrent dispatch. Known pre-acceptance rate-limit failures can retry after
  two minutes, at most three attempts within the slot window. Accepted/ambiguous
  attempts are never resent; each device's accepted ticket survives partial retry.
- Receipt lookup starts 15 minutes after submission and repeats every 15 minutes.
  Missing receipts become uncertain before Expo's 24-hour retention expires.
  `delivered` means provider handoff, not a view/open. DeviceNotRegistered only
  deactivates the matching token/binding if it has not since re-registered.
  Abandoned send leases become uncertain rather than being resent automatically.

## Rollout

1. Apply `supabase/migrations/20261217_notification_worker.sql` and then
   `supabase/migrations/20261217_notification_defaults_on.sql`. Older foundation,
   midnight and registration migrations have already been applied; do not rerun.
   The default-on migration enables existing slots and removes client access to
   `notification_preferences`. It does not enable templates, Cron or the worker.
2. Deploy the backend with `NOTIFICATION_SENDING_ENABLED=false`. Set a random
   server-only `NOTIFICATION_CRON_SECRET` of at least 32 characters. Optional
   `EXPO_ACCESS_TOKEN` supports Expo push access-token protection. Set the HTTP
   worker timeout to at least 75 seconds. Provider work is bounded to about
   40 seconds plus query/request completion. `NOTIFICATION_BATCH_SIZE` defaults
   to 100, bounded to 1–500; monitor queue latency before scaling audiences.
3. Enable reviewed templates in the canonical CSV/Sheet and apply the importer.
   No templates are enabled by this code. Keep existing stable keys.
4. Restrict the worker to test account UUIDs using `NOTIFICATION_SEND_USER_IDS`
   (comma separated). Device registrations already exist. Set test due times
   a few minutes ahead in server-managed `notification_preferences`, run the
   read-only preview, then test restricted live delivery. No app update is needed.
5. Follow [notification-cron.md](notification-cron.md) to set up Supabase Vault
   and the revised gated Cron job. Deploy signed-request verification before
   enabling the job. Supabase checks for work every minute but only calls Fly
   for due reminders/retries/receipts, and handles expired-row cleanup locally.
6. Keep both the Cron account scope and Fly account allowlist during testing.
   Broad rollout requires deliberately opening both scopes; the Cron guide has
   the activation, pause and rollout SQL. The setup script leaves the job disabled.

From backend/, preview without writes or sends:

```sh
venv/bin/python -m app.tools.notification_worker
```

The allowlist also restricts previews. `--send` requires the global sending flag.
Neither CLI nor HTTP accepts arbitrary user/time overrides for live sends.

## Verification and observation

```sh
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -p no:cacheprovider tests/test_notification_worker.py tests/test_notification_devices.py tests/test_notification_importer.py tests/test_daily_challenge.py
```

The schema integration test additionally uses a disposable `notification_test`
database to validate migration upgrades, default-on registration, backend-only
configuration, DST, unique slots, claims and expired leases. No production database
is used for it. The app has no reminder-choice tests or UI remaining; its existing
push-registration, device-sync and legacy-reminder-cleanup tests remain relevant.

Inspect `notification_deliveries` for rendered snapshots, skip reasons, attempt
counts, statuses and per-device ticket results. No raw Expo token/installation
secret is stored in delivery history. Cron and pg_net histories show invocation
failures; expired leases are recovered conservatively.

Test: OS permission denied; logout; lunch skipped after lesson; evening allowed
following lesson; evening skipped after challenge; milestone priority; language
fallback; two devices; repeated ticks; receipts; timeout/partial failure; dead-token
cleanup. These device checks need the deployed backend and restricted test sends;
local tests do not prove production delivery or exactly-once provider behavior.
