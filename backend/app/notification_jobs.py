"""Private entry point for a Supabase Cron/pg_net HTTP trigger."""
import hmac
from hashlib import sha256
import time
import os

from flask import Blueprint, current_app, jsonify, request

from app.notification_worker import tick

notification_jobs = Blueprint('notification_jobs', __name__)


@notification_jobs.post('/api/internal/notifications/tick')
def notification_tick():
    secret = os.getenv('NOTIFICATION_CRON_SECRET', '')
    if len(secret) < 32:
        return jsonify({'error': 'Notification worker is not configured'}), 503
    timestamp = request.headers.get('X-Notification-Timestamp')
    signature = request.headers.get('X-Notification-Signature')
    if timestamp is not None or signature is not None:
        try:
            fresh = abs(time.time() - int(timestamp)) <= 300
        except (TypeError, ValueError, OverflowError):
            fresh = False
        message = (timestamp or '').encode() + b'.' + request.get_data(cache=True)
        expected = hmac.new(secret.encode(), message, sha256).hexdigest()
        authorized = fresh and hmac.compare_digest((signature or '').encode(), expected.encode())
    else:
        # Retain existing server-side/manual callers. Supabase Cron signs the raw
        # body instead, so a shared bearer credential never enters pg_net's queue.
        supplied = request.headers.get('Authorization', '')
        authorized = hmac.compare_digest(supplied.encode(), f'Bearer {secret}'.encode())
    if not authorized:
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        return jsonify(tick())
    except Exception as exc:
        current_app.logger.warning('Notification tick failed (%s)', type(exc).__name__)
        return jsonify({'error': 'Notification worker failed'}), 503
