# Notification device registration

This connects Expo push tokens to signed-in users. It does not schedule or send
notifications and does not enable either reminder preference.

## Rollout

There is no user-facing reminder switch. Users control notifications through
iOS/Android settings. The released registration code works with the backend-only
default-on migration and scheduler, without another Expo Update.

1. Apply `supabase/migrations/20261217_notification_device_registration.sql`
   after the already-applied notification foundation migration. Keep migration
   files in version control; do not rerun the foundation migration.
2. Deploy the backend containing `app/notification_devices.py` and its blueprint
   registration. It uses the existing Supabase service-role configuration.
3. Test the app JavaScript change on a compatible preview installation. Confirm
   that login creates an active `notification_devices` row, permission changes
   update it, logout deactivates it, and switching accounts transfers the install.
   Verify that timezone and language reach `notification_preferences`. After the
   default-on migration, both backend reminder slots default on; OS permission
   and active device registration still determine whether a phone can receive them.
4. Publish the tested JavaScript update through the existing Expo Updates setup
   to a compatible runtime. No native dependencies or native configuration were
   changed by this registration work. Do not publish unrelated working-tree
   changes accidentally. A new store build is not part of this rollout.

Devices sync on app startup/login, foreground, native token refresh and language
changes, when notification permission already exists. Automatic sync does not
show a permission prompt. The existing explicit registration control can request
permission. A closed app cannot upload a registration until it next runs.

## API and account safety

`POST /api/app/notifications/devices/register` requires a Supabase bearer token.
The backend verifies that token and derives the user ID from it. It accepts an
installation UUID, installation secret, monotonically increasing binding version,
platform, Expo token, permission status, IANA timezone and language (`en`/`th`).
Clients cannot choose a user ID. Tokens and installation credentials are never
returned in API errors or logs.

`POST /api/app/notifications/devices/deactivate` uses the installation UUID,
secret, binding version and platform. This narrow capability only deactivates its
own installation; it cannot read data or register an account. It works after
logout without retaining a login token. SQL RPC execution is service-role only.
The database stores a hash of the installation secret, never the secret itself.
The client stores its installation identity and pending cleanup in SecureStore.

Version checks and transaction locking prevent delayed registration requests from
restoring an old account association, and prevent delayed logout requests from
removing a newer login. An inactive, unowned tombstone handles logout arriving
before initial registration. The migration therefore permits a null user/token
only on inactive rows. Moving a token to a replacement install deactivates the
old association.

Offline logout queues cleanup persistently and retries on the next active app
session. The server cannot learn about an offline logout until connectivity and
a retry occur. The scheduler and receipt worker have a separate rollout in
[notification-scheduler.md](notification-scheduler.md), including handling Expo
`DeviceNotRegistered` responses.

## Verification

From `backend/`:

```sh
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -m pytest -p no:cacheprovider tests/test_notification_devices.py -q
```

`tests/test_notification_schema.py` additionally exercises the migrations against
an explicitly configured disposable PostgreSQL database named `notification_test`;
it rolls back its fixture transaction. Never use a production database for it.

From the mobile repository:

```sh
node --test scripts/push-registration.test.cjs scripts/push-device-sync.test.cjs
./node_modules/.bin/tsc --noEmit
```
