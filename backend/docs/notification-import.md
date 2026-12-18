# Notification foundation and copy import

Four tables support the notification system: `notification_templates`,
`notification_preferences`, `notification_devices`, and `notification_deliveries`.
The foundation migration creates no Cron job and sends nothing. Device
registration rollout is described in [notification-device-registration.md](notification-device-registration.md).
The backend scheduler and receipt worker are implemented separately;
see [notification-scheduler.md](notification-scheduler.md) for their disabled-by-default rollout.

Apply these migrations to the same Supabase project as the app, in this order:

1. `supabase/migrations/20261217_daily_challenge_midnight.sql`
2. `supabase/migrations/20261217_notification_foundation.sql`

The first extends today's unfinished/expired challenge sessions to the next local
midnight. Historical sessions and completed sessions are unchanged. Deploy the
backend midnight change with this migration. New sessions use next midnight in
their supplied IANA timezone; the session keeps that timezone fixed. The streak
still uses the existing shared user/check-in records.

## Import the public working Sheet

From `backend/`, install `requirements.txt`. Reads use the public XLSX export, so
Google credentials are unnecessary. The importer reads only `Lunchtime copy` and
`Evening copy`. It keeps physical sheet rows, supports repeated section headers,
and inherits blank `When` values only within the same section.

```sh
venv/bin/python app/tools/notification_importer.py
```

The first command validates without accessing Supabase. Without keys it reports
temporary preview IDs; these can never be written directly to the database.

The permanent `data/notification_templates.csv` is the initial 77-message snapshot
from the supplied Sheet, with persistent keys and all templates disabled. It can
be used for the first import immediately after applying the migrations:

```sh
venv/bin/python app/tools/notification_importer.py --csv data/notification_templates.csv
venv/bin/python app/tools/notification_importer.py --csv data/notification_templates.csv --apply
```

The matching Sheet exports are saved permanently at:

- `data/notification_sheet_keys/lunchtime-keyed.csv`
- `data/notification_sheet_keys/evening-keyed.csv`

They retain the original columns and add `template_key` with the same IDs as the
initial snapshot. Add that column to each original tab, matching rows. Alternatively
import each keyed CSV into its matching tab; CSV does not preserve Sheet formatting.
These exports reflect the December 17 snapshot. If rows have since moved or changed,
match by content before copying keys rather than pasting by row position.

Keep each key attached to its message when editing or reordering rows. Never
regenerate the existing IDs after importing. New messages need new unique keys.

For future imports, use the keyed live Sheet or an updated canonical CSV. The
initial snapshot does not automatically track subsequent Sheet edits.

Once the Sheet has keys, rerun the default command, adding `--apply` to import it.
For a private/offline workbook export, use `--xlsx /path/to/copy.xlsx`.

For a completely new, unimported workbook, a one-time bootstrap command is available:

```sh
venv/bin/python app/tools/notification_importer.py --xlsx new-copy.xlsx --bootstrap-keys data/new_notification_keys
```

It creates a canonical `notification-templates.csv` and keyed versions of both tabs.
It refuses to overwrite existing output. Do not bootstrap the existing 77 templates
again; their permanent keys are already saved in the files above.

`--apply` loads `backend/.env`. Configure `SUPABASE_URL` and
`SUPABASE_SERVICE_ROLE_KEY` (or an existing service-role `SUPABASE_KEY`). The
database grants the import RPC only to `service_role`. No raw credential values
are printed. The importer never applies schema migrations automatically.

All rows are validated before the single import RPC. The RPC upserts by `key`,
preserving IDs and creation timestamps. Group consistency is enforced again in
Postgres against all existing group members, including rows absent from the Sheet.
A failed import rolls back entirely. Removed source rows are not deleted or
disabled implicitly; set an optional `enabled` column to `FALSE` explicitly.

## Content and rule fields

Templates default to **disabled**. An optional `enabled` column accepts TRUE/FALSE,
yes/no or 1/0. Missing/blank is FALSE and is authoritative on every import. Enable
selected rows only when their copy and eligibility have been reviewed and the
sender is ready. This importer does not enable any reminders for users.

`When` is mapped to a small supported vocabulary:

| Condition | kind | Priority |
| --- | --- | --- |
| No streak yet / first challenge | streak_start | 50 |
| Never completed a challenge | first_challenge | 70 |
| Streak broken / restart today | streak_restart | 50 |
| Streak not earned today | streak_continue | 50 |
| Streak earned through a lesson | streak_earned | 50 |
| Challenge started, incomplete | challenge_in_progress | 90 |
| Challenge inactivity: day N | challenge_inactive | 80 |
| Today would earn day N | streak_milestone | 100 |
| Today would earn day 30, 40, 50 (every 10 days) | streak_milestone | 100 |

Rules use either `day_value` or `every_days` with `from_day`, never arbitrary JSON.
All templates in a group must share slot, kind, day fields and priority. Unknown
conditions, invalid intervals, duplicate keys, incomplete copy pairs and unsupported
placeholders fail validation. Scheduling must first apply the global slot conditions:
lunchtime requires an unearned streak; evening requires an incomplete challenge.
These conditions are not overridden by template priority. First-challenge and
streak-start are distinct audiences; a lesson can earn a streak without completing
a challenge.

The sender should choose groups by `priority DESC, group_key ASC`, then rotate
templates within that group while excluding the prior day's template where possible.
Only select groups eligible for the current user, including prior challenge history
for inactivity messages. Priority does not itself determine eligibility.

Both English fields are required. Thai may be fully present or fully absent; a
missing pair falls back to the complete English pair. Partial Thai translations
are rejected. Placeholder names must match between languages. Supported names are
`{streak_days}`, `{target_streak_days}` and `{deadline_time}`. Authored `(x)` in
milestone copy is normalized to `{target_streak_days}`. The sender must render these
from actual user state before enqueueing, and store the rendered copy in deliveries.

## Delivery and device contract

Only the backend/service role can write devices, templates or deliveries. Users
can read their own devices. The default-on migration makes reminder configuration
backend-only and enables both slots by default. Users control notification
permission through OS settings; timezone values must be valid IANA names.
Client APIs must verify authentication before reassociating installation IDs/tokens.
An account switch updates the existing install association; sign-out must deactivate
it. `DeviceNotRegistered` must deactivate its token. Neither is performed by this
content importer.

The sender inserts one delivery per `(user_id, local_date, slot)` and calls
`claim_notification_delivery(id)` before dispatch. Only one worker can claim it.
Known pre-acceptance failures can be marked `failed, retryable=true`; accepted
tickets must not be resent. Expired worker leases become `uncertain`, requiring
provider reconciliation before retry. This avoids claiming that a unique database
row guarantees exactly-once external delivery.

`device_results` is a per-device JSONB array, for example:

```json
[{"device_id":"<uuid>","expo_ticket_id":"<ticket>","status":"submitted","error":null}]
```

Save a device attempt before sending; distinguish rejected attempts from unknown
outcomes. Store ticket IDs and receipt results per device, preserving already
accepted attempts on retry. A successful Expo receipt means APNs/FCM handoff, not
that the user saw the message. No sensitive token needs to appear in delivery logs.

## Verification

```sh
venv/bin/python -m pytest tests/test_notification_importer.py tests/test_daily_challenge.py
```

`tests/test_notification_schema.py` runs integration checks against a **disposable**
PostgreSQL database named `notification_test` when `NOTIFICATION_TEST_DATABASE_URL` is set. It creates a
minimal Supabase-role/auth fixture, applies the foundation, midnight and device
registration migrations, and rolls the entire
test transaction back. Never point it at a shared or production database.
