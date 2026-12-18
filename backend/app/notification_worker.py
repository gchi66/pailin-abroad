"""Bounded scheduler, Expo dispatch and receipt reconciliation. Sending is disabled until explicitly activated."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import time as clock
from uuid import UUID

import requests

from app.notification_rules import as_date, eligible, facts, render, select_template, skip_reason
from app.supabase_client import supabase_admin

UTC = timezone.utc


def utcnow():
    return datetime.now(UTC)


def parsed(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value


def send_enabled():
    return os.getenv('NOTIFICATION_SENDING_ENABLED', '').lower() == 'true'


def allowed_users():
    raw = os.getenv('NOTIFICATION_SEND_USER_IDS', '').strip()
    return [str(UUID(value.strip())) for value in raw.split(',')] if raw else None


class Expo:
    def post(self, path, payload):
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json'}
        token = os.getenv('EXPO_ACCESS_TOKEN')
        if token:
            headers['Authorization'] = f'Bearer {token}'
        # requests does not retry POSTs automatically. A timeout after acceptance
        # is ambiguous and must not produce a second notification.
        return requests.post(f'https://exp.host/--/api/v2/push/{path}', json=payload,
                             headers=headers, timeout=(3, 10))


class Store:
    def __init__(self, db=None):
        self.db = db if db is not None else supabase_admin

    def rpc(self, name, params):
        return self.db.rpc(name, params).execute().data

    def candidates(self, now, limit, users):
        return self.rpc('notification_due_candidates', {'p_now': now.isoformat(), 'p_limit': limit, 'p_user_ids': users}) or []

    def state(self, user_id, today):
        return self.rpc('notification_user_state', {'p_user_id': user_id, 'p_today': str(today)})

    def preferences(self, user_id):
        rows = self.db.table('notification_preferences').select('*').eq('user_id', user_id).limit(1).execute().data or []
        return rows[0] if rows else None

    def templates(self):
        return self.db.table('notification_templates').select('*').eq('enabled', True).execute().data or []

    def template(self, template_id):
        rows = self.db.table('notification_templates').select('*').eq('id', template_id).eq('enabled', True).limit(1).execute().data or []
        return rows[0] if rows else None

    def recent(self, user_id, today):
        return self.db.table('notification_deliveries').select('template_key').eq('user_id', user_id).gte(
            'local_date', str(as_date(today) - timedelta(days=1))).lte('local_date', str(today)).neq('status', 'skipped').execute().data or []

    def enqueue(self, row):
        return self.db.table('notification_deliveries').upsert(row, on_conflict='user_id,local_date,slot', ignore_duplicates=True).execute().data or []

    def pending(self, now, limit, users):
        query = self.db.table('notification_deliveries').select('*').in_('status', ['pending', 'failed']).or_('status.eq.pending,retryable.eq.true').lte(
            'available_at', now.isoformat()).gt('expires_at', now.isoformat()).order('available_at').limit(limit)
        if users is not None:
            query = query.in_('user_id', users)
        return query.execute().data or []

    def claim(self, delivery_id):
        rows = self.rpc('claim_notification_delivery', {'p_delivery_id': delivery_id, 'p_lease_seconds': 120}) or []
        return rows[0] if rows else None

    def save(self, delivery, **patch):
        rows = self.db.table('notification_deliveries').update(patch).eq('id', delivery['id']).eq(
            'claim_token', delivery['claim_token']).eq('status', 'processing').gt(
            'lease_expires_at', utcnow().isoformat()).execute().data or []
        if not rows:
            raise RuntimeError('Notification delivery lease lost')
        delivery.update(patch)

    def window_valid(self, delivery, now):
        return self.rpc('notification_slot_is_due', {
            'p_user_id': delivery['user_id'], 'p_slot': delivery['slot'], 'p_date': delivery['local_date'],
            'p_timezone': delivery['timezone'], 'p_now': now.isoformat(),
        }) is True

    def devices(self, user_id):
        return self.db.table('notification_devices').select('*').eq('user_id', user_id).eq('is_active', True).in_(
            'permission_status', ['granted', 'provisional']).execute().data or []

    def disable_token(self, attempt):
        # A receipt for an old binding/token must not disable a newer registration.
        rows = self.db.table('notification_devices').select('*').eq('id', attempt['device_id']).limit(1).execute().data or []
        if not rows:
            return
        device = rows[0]
        token = device.get('expo_push_token')
        if (not token or fingerprint(token) != attempt['token_hash'] or
                device['binding_version'] != attempt['binding_version'] or
                device['last_seen_at'] != attempt['last_seen_at']):
            return
        self.db.table('notification_devices').update({'is_active': False, 'disabled_at': utcnow().isoformat(),
            'disabled_reason': 'DeviceNotRegistered'}).eq('id', device['id']).eq('expo_push_token', token).eq(
            'binding_version', attempt['binding_version']).eq('last_seen_at', attempt['last_seen_at']).execute()

    def recover(self):
        return self.rpc('notification_recover_expired_leases', {})

    def receipts(self, limit, users):
        return self.rpc('claim_notification_receipts', {'p_limit': limit, 'p_user_ids': users}) or []


def fingerprint(token):
    return sha256(token.encode()).hexdigest()


def plan(store, candidate, templates):
    pref, slot, today = candidate['preferences'], candidate['slot'], as_date(candidate['local_date'])
    state = store.state(pref['user_id'], today)
    reason = skip_reason(pref, slot, state, today)
    template = None
    if not reason:
        recent = {r['template_key'] for r in store.recent(pref['user_id'], today)}
        template = select_template(templates, slot, state, today, recent)
        if not template:
            reason = 'no_eligible_template'
    row = {'user_id': pref['user_id'], 'local_date': str(today), 'slot': slot,
           'timezone': pref['timezone'], 'language': pref['language'], 'expires_at': candidate['expires_at'],
           'status': 'skipped' if reason else 'pending', 'last_error': reason}
    if template:
        language, title, body = render(template, pref['language'], state, today)
        row.update(template_id=template['id'], template_key=template['key'], group_key=template['group_key'],
                   language=language, title=title, body=body)
    return row


def finish(store, delivery, results, now, **extra):
    statuses = [r['status'] for r in results]
    can_retry = any(r.get('retryable') and r['status'] == 'failed' for r in results)
    can_retry = can_retry and delivery['attempt_count'] < 3 and now + timedelta(minutes=2) < parsed(delivery['expires_at'])
    if 'uncertain' in statuses or 'sending' in statuses:
        status, can_retry = 'uncertain', False
    elif can_retry:
        status = 'failed'
    elif 'submitted' in statuses:
        status = 'submitted'
    elif statuses and all(s == 'delivered' for s in statuses):
        status = 'delivered'
    elif 'delivered' in statuses:
        status = 'partial_failure'
    else:
        status = 'failed'
    store.save(delivery, device_results=results, status=status, retryable=bool(can_retry),
               available_at=(now + timedelta(minutes=2)).isoformat(), **extra)


def dispatch(store, expo, delivery, now=None):
    now = now or utcnow()
    pref = store.preferences(delivery['user_id'])
    state = store.state(delivery['user_id'], as_date(delivery['local_date']))
    reason = skip_reason(pref, delivery['slot'], state, delivery['local_date'])
    if not reason and (now >= parsed(delivery['expires_at']) or not store.window_valid(delivery, now)):
        reason = 'schedule_changed_or_expired'
    template = store.template(delivery['template_id']) if not reason and delivery.get('template_id') else None
    if not reason and (not template or not eligible(template, facts(state, delivery['local_date']))):
        reason = 'template_disabled_or_audience_changed'
    results = list(delivery.get('device_results') or [])
    if not reason:
        language, title, body = render(template, pref['language'], state, delivery['local_date'])
        if language != delivery['language']:
            if results:
                reason = 'language_changed_after_partial_send'
            else:
                store.save(delivery, language=language, title=title, body=body)
    if reason:
        # Preserve receipt reconciliation for attempts already accepted by Expo.
        if results:
            for r in results:
                if r['status'] == 'failed':
                    r['retryable'] = False
            finish(store, delivery, results, now, last_error=reason)
        else:
            store.save(delivery, status='skipped', retryable=False, last_error=reason)
        return
    devices = store.devices(delivery['user_id'])
    pending = []
    accepted_hashes = {r.get('token_hash') for r in results if r['status'] != 'failed' or not r.get('retryable')}
    for device in devices:
        token = device.get('expo_push_token')
        if not token or fingerprint(token) in accepted_hashes:
            continue
        # No resend for a previously accepted, final or ambiguous attempt, even
        # after a token refresh. Only explicit pre-acceptance rejections may retry.
        previous = [r for r in results if r['device_id'] == device['id']]
        if previous and not (previous[-1]['status'] == 'failed' and previous[-1].get('retryable')):
            continue
        if previous and (previous[-1]['binding_version'] != device['binding_version'] or previous[-1]['token_hash'] != fingerprint(token)):
            continue
        pending.append((device, {'device_id': device['id'], 'binding_version': device['binding_version'],
            'last_seen_at': device['last_seen_at'], 'token_hash': fingerprint(token), 'status': 'sending',
            'attempted_at': now.isoformat(), 'retryable': False}))
    if not pending:
        if results:
            finish(store, delivery, results, now)
        else:
            store.save(delivery, status='skipped', retryable=False, last_error='no_active_devices')
        return
    for offset in range(0, len(pending), 100):
        chunk = pending[offset:offset + 100]
        attempts = [attempt for _, attempt in chunk]
        # Replace only explicitly rejected attempts. Accepted tickets survive.
        replacing = {r['device_id'] for r in attempts}
        results = [r for r in results if r['device_id'] not in replacing] + attempts
        store.save(delivery, device_results=results)
        messages = [{'to': d['expo_push_token'], 'title': delivery['title'], 'body': delivery['body'],
                     'sound': 'default', 'channelId': 'daily-reminders', 'priority': 'high',
                     'expiration': int(parsed(delivery['expires_at']).timestamp()),
                     'data': {'destination': '/daily-challenge', 'delivery_id': delivery['id']}} for d, _ in chunk]
        try:
            response = expo.post('send', messages)
            if response.status_code == 429:
                for attempt in attempts:
                    attempt.update(status='failed', error='expo_rate_limited', retryable=True)
            elif response.status_code != 200:
                for attempt in attempts:
                    attempt.update(status='uncertain', error=f'expo_http_{response.status_code}')
            else:
                tickets = response.json().get('data')
                if not isinstance(tickets, list) or len(tickets) != len(attempts):
                    raise ValueError('Invalid Expo ticket batch')
                for attempt, ticket in zip(attempts, tickets):
                    if ticket.get('status') == 'ok' and ticket.get('id'):
                        attempt.update(status='submitted', expo_ticket_id=ticket['id'])
                    elif ticket.get('status') == 'error':
                        error = (ticket.get('details') or {}).get('error', 'expo_rejected')
                        attempt.update(status='failed', error=error, retryable=error == 'MessageRateExceeded')
                        if error == 'DeviceNotRegistered':
                            store.disable_token(attempt)
                    else:
                        attempt.update(status='uncertain', error='invalid_expo_ticket')
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            for attempt in attempts:
                if attempt['status'] == 'sending':
                    attempt.update(status='uncertain', error='expo_response_unknown')
        if any(a['status'] == 'submitted' for a in attempts) and not delivery.get('submitted_at'):
            delivery['submitted_at'] = utcnow().isoformat()
        # Persist each chunk before any later network call.
        store.save(delivery, device_results=results, submitted_at=delivery.get('submitted_at'))
    finish(store, delivery, results, utcnow())


def reconcile(store, expo, delivery, now=None):
    now = now or utcnow()
    results = list(delivery['device_results'])
    pending = [r for r in results if r['status'] == 'submitted' and r.get('expo_ticket_id')]
    try:
        response = expo.post('getReceipts', {'ids': [r['expo_ticket_id'] for r in pending]})
        if response.status_code != 200:
            raise ValueError('Receipt query unavailable')
        receipts = response.json().get('data')
        if not isinstance(receipts, dict):
            raise ValueError('Invalid receipt response')
        for attempt in pending:
            receipt = receipts.get(attempt['expo_ticket_id'])
            if not receipt:
                if now - parsed(attempt['attempted_at']) >= timedelta(hours=23):
                    attempt.update(status='uncertain', error='receipt_missing_before_expiry')
                continue
            if receipt.get('status') == 'ok':
                attempt.update(status='delivered', retryable=False)
            elif receipt.get('status') == 'error':
                error = (receipt.get('details') or {}).get('error', 'receipt_rejected')
                attempt.update(status='failed', error=error, retryable=False)
                if error == 'DeviceNotRegistered':
                    store.disable_token(attempt)
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        pass  # Keep accepted tickets; retry receipt lookup, never resend them.
    finish(store, delivery, results, now, receipt_checked_at=now.isoformat())


def tick(store=None, expo=None, *, dry_run=False, now=None, limit=None):
    if not dry_run and not send_enabled():
        return {'enabled': False, 'planned': 0, 'processed': 0, 'receipts': 0}
    limit = max(1, min(500, int(os.getenv('NOTIFICATION_BATCH_SIZE', '100')) if limit is None else limit))
    deadline = clock.monotonic() + 40
    users = allowed_users()
    store, expo = store or Store(), expo or Expo()
    now = now or utcnow()
    summary = {'enabled': not dry_run, 'planned': 0, 'processed': 0, 'receipts': 0, 'errors': 0}
    templates = store.templates()
    candidates = store.candidates(now, limit, users)
    previews = []
    for candidate in candidates:
        if not dry_run and clock.monotonic() >= deadline - 25:
            break
        row = plan(store, candidate, templates)
        if dry_run:
            previews.append(row)
        else:
            summary['planned'] += len(store.enqueue(row))
    if dry_run:
        return {**summary, 'previews': previews}
    store.recover()
    # Give receipts a first pass so a continuous send backlog cannot starve
    # reconciliation until Expo's receipt retention expires.
    for _ in range(min(limit, 5)):
        if clock.monotonic() >= deadline:
            break
        claimed = store.receipts(1, users)
        if not claimed:
            break
        try:
            reconcile(store, expo, claimed[0])
            summary['receipts'] += 1
        except Exception:
            summary['errors'] += 1
    # Bound the number of new provider requests, and leave time for the next tick.
    for delivery in store.pending(utcnow(), limit, users):
        if clock.monotonic() >= deadline:
            break
        claimed = store.claim(delivery['id'])
        if not claimed:
            continue
        try:
            dispatch(store, expo, claimed)
            summary['processed'] += 1
        except Exception:
            # Do not log credential-bearing provider bodies. The expired lease
            # recovery will mark any unconfirmed attempts uncertain.
            summary['errors'] += 1
    # Claim only one receipt delivery at a time to avoid leasing work we cannot
    # finish before the endpoint deadline.
    for _ in range(max(0, limit - summary['receipts'])):
        if clock.monotonic() >= deadline:
            break
        claimed = store.receipts(1, users)
        if not claimed:
            break
        try:
            reconcile(store, expo, claimed[0])
            summary['receipts'] += 1
        except Exception:
            summary['errors'] += 1
    return summary
