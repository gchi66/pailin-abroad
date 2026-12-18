from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace

from flask import Flask
import pytest
import requests

rules = import_module('app.notification_rules')
worker = import_module('app.notification_worker')
jobs = import_module('app.notification_jobs')
NOW = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
TODAY = NOW.date()
PREF = {'user_id': 'user-a', 'timezone': 'UTC', 'language': 'en', 'lunchtime_enabled': True,
        'evening_enabled': True, 'lunchtime_time': '12:00:00', 'evening_time': '20:00:00'}
STATE = {'daily_streak': 6, 'last_checkin_date': '2030-01-01', 'last_challenge_date': '2030-01-01', 'challenge_status': None}
TEMPLATE = {'id': 'template', 'key': 'normal_one', 'group_key': 'normal', 'kind': 'streak_continue',
            'slot': 'lunchtime', 'enabled': True, 'priority': 50, 'title_en': 'Keep going', 'body_en': 'Earn day {target_streak_days}',
            'title_th': 'ฝึกกันต่อ', 'body_th': 'เก็บสตรีควันที่ {target_streak_days}'}
DEVICE = {'id': 'device-a', 'binding_version': 1, 'expo_push_token': 'ExponentPushToken[test-device-a]', 'last_seen_at': NOW.isoformat()}


def delivery(**patch):
    return {'id': 'delivery-a', 'claim_token': 'claim', 'attempt_count': 1, 'user_id': 'user-a', 'slot': 'lunchtime',
            'local_date': str(TODAY), 'timezone': 'UTC', 'template_id': 'template', 'language': 'en', 'title': 'Keep going', 'body': 'Earn day 7',
            'expires_at': (NOW + timedelta(minutes=30)).isoformat(), 'device_results': [], **patch}


class Store:
    def __init__(self):
        self.pref, self.user_state, self.live_template = deepcopy(PREF), deepcopy(STATE), deepcopy(TEMPLATE)
        self.device_rows = [deepcopy(DEVICE)]
        self.writes, self.disabled, self.enqueued = [], [], []
        self.recovered = 0
    def preferences(self, _): return self.pref
    def state(self, *_): return self.user_state
    def template(self, _): return self.live_template
    def devices(self, _): return self.device_rows
    def window_valid(self, delivery, now):
        return self.pref['timezone'] == delivery['timezone'] and self.pref[f"{delivery['slot']}_time"] <= now.strftime('%H:%M:%S')
    def recent(self, *_): return []
    def templates(self): return [self.live_template]
    def candidates(self, *_): return [{'preferences': self.pref, 'slot': 'lunchtime', 'local_date': str(TODAY), 'expires_at': (NOW + timedelta(minutes=30)).isoformat()}]
    def save(self, row, **patch):
        self.writes.append(deepcopy(patch)); row.update(patch)
    def disable_token(self, attempt): self.disabled.append(attempt['device_id'])
    def enqueue(self, row): self.enqueued.append(row); return [row]
    def recover(self): self.recovered += 1
    def pending(self, *_): return []
    def receipts(self, *_): return []


class Expo:
    def __init__(self, payload=None, code=200, error=None):
        self.payload, self.code, self.error, self.calls = payload, code, error, []
    def post(self, path, payload):
        self.calls.append((path, payload))
        if self.error: raise self.error
        return SimpleNamespace(status_code=self.code, json=lambda: self.payload)


@pytest.mark.parametrize('slot,state,expected', [
    ('lunchtime', {**STATE, 'last_checkin_date': str(TODAY)}, 'streak_already_earned'),
    ('evening', {**STATE, 'last_checkin_date': str(TODAY)}, None),
    ('evening', {**STATE, 'challenge_status': 'completed'}, 'challenge_already_completed'),
    ('evening', {**STATE, 'last_challenge_date': str(TODAY)}, 'challenge_already_completed'),
    ('lunchtime', STATE, None),
])
def test_slot_conditions_use_shared_streak_and_challenge(slot, state, expected):
    assert rules.skip_reason(PREF, slot, state, TODAY) == expected


def test_disabled_reminders_always_skip():
    assert rules.skip_reason({**PREF, 'evening_enabled': False}, 'evening', STATE, TODAY) == 'reminders_disabled'


def test_streak_earned_by_lesson_does_not_create_a_separate_challenge_streak():
    f = rules.facts({**STATE, 'last_checkin_date': str(TODAY), 'last_challenge_date': '2029-12-31'}, TODAY)
    assert f['earned'] and f['active'] == 6 and f['inactive_days'] == 2
    assert not rules.eligible({**TEMPLATE, 'kind': 'streak_milestone', 'day_value': 7}, f)
    assert rules.eligible({**TEMPLATE, 'kind': 'challenge_inactive', 'day_value': 2}, f)


@pytest.mark.parametrize('target,expected', [(7, True), (14, True), (13, False), (6, False)])
def test_recurring_milestone(target, expected):
    template = {**TEMPLATE, 'kind': 'streak_milestone', 'day_value': None, 'every_days': 7, 'from_day': 7}
    assert rules.eligible(template, {'earned': False, 'target': target}) is expected


def test_broken_streak_restarts_even_if_cache_contains_a_large_old_number():
    f = rules.facts({**STATE, 'daily_streak': 100, 'last_checkin_date': '2029-12-25'}, TODAY)
    assert f['target'] == 1 and f['active'] == 0
    assert rules.eligible({**TEMPLATE, 'kind': 'streak_restart'}, f)


def test_inactive_messages_require_previous_challenge_completion():
    f = rules.facts({**STATE, 'last_challenge_date': None}, TODAY)
    assert not rules.eligible({**TEMPLATE, 'kind': 'challenge_inactive', 'day_value': 2}, f)


def test_priority_rule_tie_break_and_rotation():
    templates = [TEMPLATE, {**TEMPLATE, 'key': 'normal_two'},
                 {**TEMPLATE, 'key': 'milestone', 'group_key': 'milestone', 'kind': 'streak_milestone', 'day_value': 7, 'priority': 100}]
    assert rules.select_template(templates, 'lunchtime', STATE, TODAY, {'milestone'})['key'] == 'milestone'
    assert rules.select_template(templates[:2], 'lunchtime', STATE, TODAY, {'normal_one'})['key'] == 'normal_two'
    tied = [{**TEMPLATE, 'group_key': 'z'}, {**TEMPLATE, 'group_key': 'a'}]
    assert rules.select_template(tied, 'lunchtime', STATE, TODAY)['group_key'] == 'a'


def test_thai_copy_and_complete_english_fallback():
    language, title, body = rules.render(TEMPLATE, 'th', STATE, TODAY)
    assert language == 'th' and '7' in body
    assert rules.render({**TEMPLATE, 'body_th': None}, 'th', STATE, TODAY) == ('en', 'Keep going', 'Earn day 7')


def test_planning_is_copy_snapshot_and_skip_has_no_template():
    store = Store(); candidate = store.candidates()[0]
    row = worker.plan(store, candidate, [TEMPLATE])
    assert row['status'] == 'pending' and row['body'] == 'Earn day 7'
    store.user_state['last_checkin_date'] = str(TODAY)
    row = worker.plan(store, candidate, [TEMPLATE])
    assert row['status'] == 'skipped' and 'template_key' not in row


@pytest.mark.parametrize('change', ['completed', 'disabled', 'time_changed', 'timezone_changed', 'template_disabled'])
def test_send_rechecks_state_preferences_and_template_before_network(change):
    store = Store(); expo = Expo()
    if change == 'completed': store.user_state['last_checkin_date'] = str(TODAY)
    if change == 'disabled': store.pref['lunchtime_enabled'] = False
    if change == 'time_changed': store.pref['lunchtime_time'] = '13:00:00'
    if change == 'timezone_changed': store.pref['timezone'] = 'Asia/Bangkok'
    if change == 'template_disabled': store.live_template = None
    row = delivery(); worker.dispatch(store, expo, row, NOW)
    assert not expo.calls and row['status'] == 'skipped'


def test_multiple_devices_receive_one_snapshot_and_attempts_are_saved_before_send():
    store = Store(); store.device_rows.append({**DEVICE, 'id': 'device-b', 'expo_push_token': 'ExponentPushToken[other-token]'})
    expo = Expo({'data': [{'status': 'ok', 'id': 'ticket-a'}, {'status': 'ok', 'id': 'ticket-b'}]})
    row = delivery(); worker.dispatch(store, expo, row, NOW)
    assert row['status'] == 'submitted' and len(row['device_results']) == 2
    assert all(r['status'] == 'sending' for r in store.writes[0]['device_results'])
    assert len(expo.calls[0][1]) == 2
    assert all(m['data']['destination'] == '/daily-challenge' and m['expiration'] for m in expo.calls[0][1])
    assert 'expo_push_token' not in row['device_results'][0]


def test_timeout_is_uncertain_and_never_automatically_resent():
    store = Store(); row = delivery(); expo = Expo(error=requests.Timeout())
    worker.dispatch(store, expo, row, NOW)
    assert row['status'] == 'uncertain' and not row['retryable']
    store.writes.clear(); expo.calls.clear()
    worker.dispatch(store, expo, row, NOW)
    assert not expo.calls


def test_partial_retry_preserves_accepted_tickets_and_only_retries_known_rejection():
    store = Store(); store.device_rows.append({**DEVICE, 'id': 'device-b', 'expo_push_token': 'ExponentPushToken[other-token]'})
    row = delivery(); expo = Expo({'data': [{'status': 'ok', 'id': 'accepted'}, {'status': 'error', 'details': {'error': 'MessageRateExceeded'}}]})
    worker.dispatch(store, expo, row, NOW)
    assert row['retryable'] and row['status'] == 'failed'
    expo = Expo({'data': [{'status': 'ok', 'id': 'second-ticket'}]})
    worker.dispatch(store, expo, row, NOW)
    assert len(expo.calls[0][1]) == 1
    assert expo.calls[0][1][0]['to'] == store.device_rows[1]['expo_push_token']
    assert {r['expo_ticket_id'] for r in row['device_results']} == {'accepted', 'second-ticket'}


def test_bad_ticket_batch_is_uncertain():
    row = delivery(); worker.dispatch(Store(), Expo({'data': []}), row, NOW)
    assert row['status'] == 'uncertain'


def test_device_not_registered_ticket_disables_only_affected_device():
    store = Store(); row = delivery()
    worker.dispatch(store, Expo({'data': [{'status': 'error', 'details': {'error': 'DeviceNotRegistered'}}]}), row, NOW)
    assert store.disabled == ['device-a'] and row['status'] == 'failed' and not row['retryable']


def submitted():
    return {'device_id': 'device-a', 'binding_version': 1, 'last_seen_at': NOW.isoformat(), 'token_hash': 'hash',
            'status': 'submitted', 'expo_ticket_id': 'ticket-a', 'attempted_at': NOW.isoformat(), 'retryable': False}


def test_receipts_record_handoff_and_never_send_a_new_notification():
    store = Store(); row = delivery(device_results=[submitted()], submitted_at=NOW.isoformat())
    expo = Expo({'data': {'ticket-a': {'status': 'ok'}}})
    worker.reconcile(store, expo, row, NOW + timedelta(minutes=15))
    assert row['status'] == 'delivered' and expo.calls[0][0] == 'getReceipts'


def test_receipt_failure_deactivates_token_and_missing_receipts_become_uncertain():
    store = Store(); row = delivery(device_results=[submitted()])
    worker.reconcile(store, Expo({'data': {'ticket-a': {'status': 'error', 'details': {'error': 'DeviceNotRegistered'}}}}), row, NOW)
    assert store.disabled == ['device-a'] and row['status'] == 'failed'
    row = delivery(device_results=[submitted()])
    worker.reconcile(store, Expo({'data': {}}), row, NOW + timedelta(hours=23))
    assert row['status'] == 'uncertain'


def test_receipt_network_error_preserves_ticket_for_later_check():
    row = delivery(device_results=[submitted()])
    worker.reconcile(Store(), Expo(error=requests.Timeout()), row, NOW)
    assert row['device_results'][0]['status'] == 'submitted'


def test_disabled_worker_never_touches_store_or_network(monkeypatch):
    monkeypatch.delenv('NOTIFICATION_SENDING_ENABLED', raising=False)
    assert worker.tick(store=object(), expo=object())['enabled'] is False


def test_dry_run_has_no_writes_and_uses_allowlist(monkeypatch):
    monkeypatch.setenv('NOTIFICATION_SEND_USER_IDS', '00000000-0000-0000-0000-000000000001')
    store = Store()
    result = worker.tick(store, object(), dry_run=True, now=NOW)
    assert result['previews'][0]['title'] == TEMPLATE['title_en']
    assert not store.enqueued and not store.writes and store.recovered == 0


def test_private_cron_endpoint_requires_secret_and_is_disabled_by_default(monkeypatch):
    monkeypatch.setenv('NOTIFICATION_CRON_SECRET', 's' * 40)
    monkeypatch.delenv('NOTIFICATION_SENDING_ENABLED', raising=False)
    app = Flask(__name__); app.register_blueprint(jobs.notification_jobs)
    c = app.test_client()
    assert c.post('/api/internal/notifications/tick').status_code == 401
    response = c.post('/api/internal/notifications/tick', headers={'Authorization': 'Bearer ' + 's' * 40})
    assert response.status_code == 200 and response.json['enabled'] is False


def test_language_is_refreshed_before_the_first_send():
    store = Store(); store.pref['language'] = 'th'; row = delivery()
    expo = Expo({'data': [{'status': 'ok', 'id': 'ticket'}]})
    worker.dispatch(store, expo, row, NOW)
    assert row['language'] == 'th' and expo.calls[0][1][0]['title'] == TEMPLATE['title_th']


def test_token_moved_to_a_new_install_is_not_sent_twice_after_acceptance():
    store = Store(); row = delivery(device_results=[{
        **submitted(), 'token_hash': worker.fingerprint(DEVICE['expo_push_token'])}])
    store.device_rows = [{**DEVICE, 'id': 'replacement-install'}]
    expo = Expo(); worker.dispatch(store, expo, row, NOW)
    assert not expo.calls


@pytest.mark.parametrize('code,expected,retryable', [(429, 'failed', True), (503, 'uncertain', False)])
def test_rate_limit_retries_but_ambiguous_http_failure_does_not(code, expected, retryable):
    row = delivery(); worker.dispatch(Store(), Expo(code=code), row, NOW)
    assert row['status'] == expected and row['retryable'] is retryable


def test_retry_limit_and_expiry_stop_rate_limit_retries():
    row = delivery(attempt_count=3)
    worker.dispatch(Store(), Expo(code=429), row, NOW)
    assert row['status'] == 'failed' and not row['retryable']


@pytest.mark.parametrize('change', ['token', 'binding', 'registered_again', None])
def test_old_receipt_never_disables_a_newer_device_registration(change):
    device = {**DEVICE, 'is_active': True}
    attempt = {**submitted(), 'token_hash': worker.fingerprint(DEVICE['expo_push_token'])}
    if change == 'token': device['expo_push_token'] = 'replacement-token'
    if change == 'binding': device['binding_version'] += 1
    if change == 'registered_again': device['last_seen_at'] = (NOW + timedelta(minutes=1)).isoformat()
    class Query:
        def __init__(self): self.updates = []
        def table(self, *_): return self
        def select(self, *_): return self
        def eq(self, *_): return self
        def limit(self, *_): return self
        def execute(self): return SimpleNamespace(data=[device])
        def update(self, patch): self.updates.append(patch); return self
    query = Query(); worker.Store(query).disable_token(attempt)
    assert bool(query.updates) is (change is None)


def test_lost_claim_cannot_proceed_to_the_provider():
    class LostLease(Store):
        def save(self, *args, **kwargs): raise RuntimeError('lease lost')
    expo = Expo()
    with pytest.raises(RuntimeError, match='lease lost'):
        worker.dispatch(LostLease(), expo, delivery(), NOW)
    assert not expo.calls


def test_deleted_template_skips_without_querying_a_null_identifier():
    class Deleted(Store):
        def template(self, template_id):
            assert template_id is not None
            return super().template(template_id)
    row = delivery(template_id=None); expo = Expo()
    worker.dispatch(Deleted(), expo, row, NOW)
    assert row['status'] == 'skipped' and not expo.calls


@pytest.mark.parametrize('mode,status', [('valid',200), ('stale',401), ('wrong_signature',401), ('tampered_body',401), ('invalid_timestamp',401), ('missing_signature',401)])
def test_signed_cron_requests_verify_raw_body_and_freshness(monkeypatch, mode, status):
    import hmac
    from hashlib import sha256
    import time
    secret = 's' * 64
    monkeypatch.setenv('NOTIFICATION_CRON_SECRET', secret)
    monkeypatch.delenv('NOTIFICATION_SENDING_ENABLED', raising=False)
    timestamp = str(int(time.time()) - (600 if mode == 'stale' else 0))
    if mode == 'invalid_timestamp': timestamp = 'invalid'
    signature = hmac.new(secret.encode(), timestamp.encode() + b'.{}', sha256).hexdigest()
    if mode == 'wrong_signature': signature = '0' * 64
    headers = {'X-Notification-Timestamp': timestamp, 'X-Notification-Signature': signature}
    if mode == 'missing_signature': headers.pop('X-Notification-Signature')
    app = Flask(__name__); app.register_blueprint(jobs.notification_jobs)
    response = app.test_client().post('/api/internal/notifications/tick',
        data=b'{"tampered":true}' if mode == 'tampered_body' else b'{}',
        headers=headers, content_type='application/json')
    assert response.status_code == status
    if status == 200: assert response.json['enabled'] is False
