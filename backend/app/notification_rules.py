"""Pure notification eligibility and bilingual copy selection."""
from datetime import date, datetime, timedelta
import random


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value) if value else None


def facts(state, today):
    today = as_date(today)
    last = as_date(state.get('last_checkin_date'))
    last_challenge = as_date(state.get('last_challenge_date'))
    count = max(0, int(state.get('daily_streak') or 0))
    earned = last == today
    active = count if last in (today, today - timedelta(days=1)) else 0
    return {
        'earned': earned, 'active': active, 'target': active if earned else active + 1,
        'has_history': last is not None or last_challenge is not None,
        'challenge_done': state.get('challenge_status') == 'completed' or last_challenge == today,
        'challenge_started': state.get('challenge_status') == 'in_progress',
        'never_challenge': last_challenge is None,
        'inactive_days': (today - last_challenge).days if last_challenge else None,
    }


def skip_reason(preferences, slot, state, today):
    if not preferences or not preferences.get(f'{slot}_enabled'):
        return 'reminders_disabled'
    if not state:
        return 'user_unavailable'
    f = facts(state, today)
    if slot == 'lunchtime' and f['earned']:
        return 'streak_already_earned'
    if slot == 'evening' and f['challenge_done']:
        return 'challenge_already_completed'
    return None


def eligible(template, f):
    kind = template['kind']
    if kind == 'streak_start':
        return not f['earned'] and not f['has_history']
    if kind == 'first_challenge':
        return f['never_challenge']
    if kind == 'streak_restart':
        return not f['earned'] and f['active'] == 0 and f['has_history']
    if kind == 'streak_continue':
        return not f['earned'] and f['active'] > 0
    if kind == 'streak_earned':
        return f['earned']
    if kind == 'challenge_in_progress':
        return f['challenge_started'] and not f['challenge_done']
    if kind == 'challenge_inactive':
        return f['inactive_days'] is not None and f['inactive_days'] == template['day_value']
    if kind == 'streak_milestone':
        if f['earned']:
            return False
        if template.get('day_value') is not None:
            return f['target'] == template['day_value']
        every, start = template.get('every_days'), template.get('from_day')
        return bool(every and start and f['target'] >= start and (f['target'] - start) % every == 0)
    return False


def select_template(templates, slot, state, today, recent_keys=(), choose=random.choice):
    candidates = [t for t in templates if t.get('enabled') and t['slot'] == slot and eligible(t, facts(state, today))]
    if not candidates:
        return None
    # Choose the rule first, then rotate copy within that rule. Never downgrade a
    # milestone just because its sole template was also used yesterday.
    group = min(candidates, key=lambda t: (-t['priority'], t['group_key']))['group_key']
    candidates = [t for t in candidates if t['group_key'] == group]
    fresh = [t for t in candidates if t['key'] not in recent_keys]
    return choose(fresh or candidates)


def render(template, language, state, today):
    f = facts(state, today)
    language = 'th' if language == 'th' and template.get('title_th') and template.get('body_th') else 'en'
    values = {'streak_days': f['active'], 'target_streak_days': f['target'], 'deadline_time': '00:00'}
    return language, template[f'title_{language}'].format(**values), template[f'body_{language}'].format(**values)
