"""Integration test for a disposable database named notification_test only."""
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlparse

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_notification_migrations_and_security():
    url = os.environ.get("NOTIFICATION_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set NOTIFICATION_TEST_DATABASE_URL to run PostgreSQL integration checks")
    if urlparse(url).path != "/notification_test":
        pytest.fail("Integration checks require a disposable database named notification_test")
    psql = shutil.which("psql")
    if not psql:
        pytest.fail("psql is required for schema integration tests")
    fixture = r"""
    begin;
    create role anon nologin;
    create role authenticated nologin;
    create role service_role nologin bypassrls;
    create schema auth;
    grant usage on schema auth, public to authenticated, service_role, anon;
    create function auth.uid() returns uuid language sql stable as
      'select nullif(current_setting(''request.jwt.claim.sub'', true), '''')::uuid';
    create table public.users (id uuid primary key);
    insert into public.users values ('00000000-0000-0000-0000-000000000001'), ('00000000-0000-0000-0000-000000000002');
    create table public.daily_challenge_sessions (
      id integer primary key, challenge_date date, timezone text, deadline_at timestamptz, status text
    );
    insert into public.daily_challenge_sessions values
      (1, (now() at time zone 'Asia/Bangkok')::date, 'Asia/Bangkok',
       ((now() at time zone 'Asia/Bangkok')::date + time '22:00') at time zone 'Asia/Bangkok', 'expired'),
      (2, (now() at time zone 'Asia/Bangkok')::date - 1, 'Asia/Bangkok',
       (((now() at time zone 'Asia/Bangkok')::date - 1) + time '22:00') at time zone 'Asia/Bangkok', 'expired');
    """
    migrations = []
    for filename in ("20261217_daily_challenge_midnight.sql", "20261217_notification_foundation.sql",
                     "20261217_notification_device_registration.sql"):
        sql = (ROOT / "supabase/migrations" / filename).read_text()
        migrations.append(re.sub(r"(?im)^\s*(begin|commit);\s*$", "", sql))
    assertions = r"""
    do $$ begin
      assert (select deadline_at = ((challenge_date + 1)::timestamp at time zone timezone) and status = 'in_progress'
              from daily_challenge_sessions where id = 1), 'today must extend to midnight';
      assert (select status = 'expired' and (deadline_at at time zone timezone)::time = time '22:00'
              from daily_challenge_sessions where id = 2), 'historical deadlines must be retained';
      assert not has_table_privilege('authenticated', 'notification_templates', 'INSERT');
      assert not has_table_privilege('authenticated', 'notification_deliveries', 'INSERT');
      assert not has_table_privilege('authenticated', 'notification_devices', 'UPDATE');
      assert not has_function_privilege('authenticated', 'import_notification_templates(jsonb)', 'EXECUTE');
      assert not has_function_privilege('anon', 'claim_notification_delivery(uuid,integer)', 'EXECUTE');
    end $$;

    set local role service_role;
    select import_notification_templates('[
      {"key":"test_copy_01","group_key":"test_group","slot":"lunchtime","kind":"streak_continue","priority":50,"title_en":"Original","body_en":"English body","title_th":"หัวข้อ","body_th":"เนื้อหา"},
      {"key":"test_copy_02","group_key":"test_group","slot":"lunchtime","kind":"streak_continue","priority":50,"title_en":"Second","body_en":"English body"}
    ]');
    create temporary table original_template as select id, created_at from notification_templates where key = 'test_copy_01';
    select import_notification_templates('[
      {"key":"test_copy_01","group_key":"test_group","slot":"lunchtime","kind":"streak_continue","priority":50,"title_en":"Edited","body_en":"English body","enabled":true}
    ]');
    do $$ begin
      assert (select count(*) = 2 from notification_templates), 'reimport must not duplicate';
      assert (select n.id = o.id and n.created_at = o.created_at from notification_templates n cross join original_template o where n.key = 'test_copy_01');
      begin
        perform import_notification_templates('[
          {"key":"test_copy_01","group_key":"test_group","slot":"lunchtime","kind":"streak_continue","priority":50,"title_en":"Must rollback","body_en":"Body"},
          {"key":"invalid_interval","group_key":"bad_group","slot":"lunchtime","kind":"streak_milestone","every_days":0,"from_day":30,"priority":100,"title_en":"Bad","body_en":"Body"}
        ]');
        raise exception 'invalid interval was accepted';
      exception when check_violation then null;
      end;
      assert (select title_en = 'Edited' from notification_templates where key = 'test_copy_01'), 'RPC must be atomic';
      begin
        update notification_templates set priority = 99 where key = 'test_copy_01';
        set constraints notification_templates_group_consistent immediate;
        raise exception 'inconsistent group was accepted';
      exception when check_violation then null;
      end;
      begin
        insert into notification_preferences(user_id, timezone)
          values ('00000000-0000-0000-0000-000000000001', '+07:00');
        raise exception 'offset timezone was accepted';
      exception when check_violation then null;
      end;
    end $$;

    insert into notification_preferences(user_id, timezone)
      values ('00000000-0000-0000-0000-000000000001', 'Asia/Bangkok');
    insert into notification_devices(installation_id,user_id,expo_push_token,platform) values
      ('10000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-000000000001','ExponentPushToken[test-device-one]','ios'),
      ('10000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000002','ExponentPushToken[test-device-two]','android');
    insert into notification_deliveries(id,user_id,local_date,slot,timezone,template_key,group_key,language,title,body,expires_at) values
      ('20000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-000000000001',current_date,'lunchtime','Asia/Bangkok','test_copy_01','test_group','en','Sent title','Sent body',now()+interval '1 hour');
    do $$ begin
      begin
        insert into notification_deliveries(user_id,local_date,slot,timezone,language,status,expires_at)
          values ('00000000-0000-0000-0000-000000000001',current_date,'lunchtime','Asia/Bangkok','en','skipped',now()+interval '1 hour');
        raise exception 'duplicate user/day/slot was accepted';
      exception when unique_violation then null;
      end;
      assert (select count(*) = 1 from claim_notification_delivery('20000000-0000-0000-0000-000000000001'));
      assert (select count(*) = 0 from claim_notification_delivery('20000000-0000-0000-0000-000000000001')), 'second worker must not claim';
    end $$;
    update notification_deliveries set lease_expires_at = now()-interval '1 second'
      where id = '20000000-0000-0000-0000-000000000001';
    do $$ begin
      assert (select count(*) = 0 from claim_notification_delivery('20000000-0000-0000-0000-000000000001'));
      assert (select status = 'uncertain' and not retryable from notification_deliveries
        where id = '20000000-0000-0000-0000-000000000001'), 'expired leases need reconciliation';
    end $$;
    update notification_templates set title_en = 'Later wording' where key = 'test_copy_01';
    do $$ begin
      assert (select title = 'Sent title' and body = 'Sent body' from notification_deliveries
        where id = '20000000-0000-0000-0000-000000000001'), 'delivery snapshots must survive copy edits';
    end $$;
    reset role;

    set local role authenticated;
    select set_config('request.jwt.claim.sub', '00000000-0000-0000-0000-000000000001', true);
    do $$ begin
      assert (select count(*) = 1 from notification_devices), 'device RLS exposed another user';
      assert (select not lunchtime_enabled and not evening_enabled from notification_preferences), 'reminders must default off';
      begin
        insert into notification_preferences(user_id,timezone)
          values ('00000000-0000-0000-0000-000000000002','UTC');
        raise exception 'cross-user preference write was accepted';
      exception when insufficient_privilege then null;
      end;
    end $$;
    update notification_preferences set evening_enabled = true where user_id = auth.uid();
    select set_config('request.jwt.claim.sub', '00000000-0000-0000-0000-000000000002', true);
    do $$ begin
      assert (select count(*) = 0 from notification_preferences), 'preference RLS exposed another user';
    end $$;
    reset role;
    set local role service_role;
    select register_notification_device(
      '00000000-0000-0000-0000-000000000001','30000000-0000-0000-0000-000000000001',repeat('a',64),1,
      'ExponentPushToken[registered-device-one]','ios','granted','Asia/Bangkok','th');
    do $$ begin
      assert (select evening_enabled from notification_preferences where user_id='00000000-0000-0000-0000-000000000001'), 'registration must preserve reminder consent';
      assert (select language='th' from notification_preferences where user_id='00000000-0000-0000-0000-000000000001');
      begin
        perform register_notification_device(
          '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',repeat('a',64),1,
          'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
        raise exception 'same-version account theft was accepted';
      exception when serialization_failure then null;
      end;
      begin
        perform register_notification_device(
          '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',repeat('b',64),5,
          'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
        raise exception 'incorrect installation secret was accepted';
      exception when invalid_authorization_specification then null;
      end;
    end $$;
    select deactivate_notification_device('30000000-0000-0000-0000-000000000001',repeat('a',64),2,'ios');
    do $$ begin
      begin
        perform register_notification_device(
          '00000000-0000-0000-0000-000000000001','30000000-0000-0000-0000-000000000001',repeat('a',64),1,
          'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
        raise exception 'delayed pre-logout registration was accepted';
      exception when serialization_failure then null;
      end;
    end $$;
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',repeat('a',64),3,
      'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
    select deactivate_notification_device('30000000-0000-0000-0000-000000000001',repeat('a',64),2,'ios');
    do $$ begin
      assert (select is_active and user_id='00000000-0000-0000-0000-000000000002' and binding_version=3
        from notification_devices where installation_id='30000000-0000-0000-0000-000000000001'), 'stale logout disabled the new account';
    end $$;
    -- Reinstallation with the same Expo token moves it and keeps the old binding inactive.
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000002',repeat('b',64),1,
      'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
    do $$ begin
      assert (select not is_active and expo_push_token is null from notification_devices
        where installation_id='30000000-0000-0000-0000-000000000001');
      begin
        perform register_notification_device(
          '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',repeat('a',64),3,
          'ExponentPushToken[registered-device-one]','ios','granted','UTC','en');
        raise exception 'old installation stole back its token';
      exception when serialization_failure then null;
      end;
    end $$;
    -- Logout may reach the server before the first registration request arrives.
    select deactivate_notification_device('30000000-0000-0000-0000-000000000003',repeat('c',64),2,'android');
    do $$ begin
      begin
        perform register_notification_device(
          '00000000-0000-0000-0000-000000000001','30000000-0000-0000-0000-000000000003',repeat('c',64),1,
          'ExponentPushToken[registered-device-three]','android','granted','UTC','en');
        raise exception 'logout before first registration failed to revoke';
      exception when serialization_failure then null;
      end;
    end $$;
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000003',repeat('c',64),3,
      'ExponentPushToken[registered-device-three]','android','granted','UTC','en');
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000003',repeat('c',64),3,
      null,'android','denied','UTC','en');
    do $$ begin
      assert (select not is_active and permission_status='denied' from notification_devices
        where installation_id='30000000-0000-0000-0000-000000000003');
      assert not has_function_privilege('authenticated', 'register_notification_device(uuid,uuid,text,bigint,text,text,text,text,text)', 'EXECUTE');
      assert not has_function_privilege('anon', 'deactivate_notification_device(uuid,text,bigint,text)', 'EXECUTE');
    end $$;
    reset role;
    rollback;
    """
    result = subprocess.run([psql, url, "-X", "-v", "ON_ERROR_STOP=1"],
                            input=fixture + "\n".join(migrations) + assertions,
                            text=True, capture_output=True, timeout=90)
    assert result.returncode == 0, result.stderr
