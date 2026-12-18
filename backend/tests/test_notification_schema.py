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
    fixture += """
    alter table public.users add column daily_streak integer default 0, add column last_checkin_date date;
    alter table public.daily_challenge_sessions add column user_id uuid;
    """
    migrations = []
    for filename in ("20261217_daily_challenge_midnight.sql", "20261217_notification_foundation.sql",
                     "20261217_notification_device_registration.sql", "20261217_notification_worker.sql"):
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
    -- Worker queries remain private and do not change opt-in defaults.
    do $$ begin
      assert not has_function_privilege('authenticated', 'notification_user_state(uuid,date)', 'EXECUTE');
      assert not has_function_privilege('anon', 'notification_due_candidates(timestamptz,integer,uuid[])', 'EXECUTE');
      assert not has_function_privilege('authenticated', 'claim_notification_receipts(integer,uuid[])', 'EXECUTE');
    end $$;
    delete from notification_deliveries;
    update notification_preferences set lunchtime_enabled = false, evening_enabled = false;
    update notification_preferences set lunchtime_enabled=true, evening_enabled=true,
      timezone='UTC', lunchtime_time='12:00', evening_time='20:00'
      where user_id='00000000-0000-0000-0000-000000000002';
    update public.users set daily_streak=6, last_checkin_date='2030-01-01'
      where id='00000000-0000-0000-0000-000000000002';
    insert into public.daily_challenge_sessions (id,user_id,challenge_date,status)
      values (3,'00000000-0000-0000-0000-000000000002','2030-01-01','completed'),
             (4,'00000000-0000-0000-0000-000000000002','2030-01-02','in_progress');
    do $$ begin
      assert (notification_user_state('00000000-0000-0000-0000-000000000002','2030-01-02')->>'daily_streak')::integer=6;
      assert notification_user_state('00000000-0000-0000-0000-000000000002','2030-01-02')->>'last_challenge_date'='2030-01-01';
      assert notification_user_state('00000000-0000-0000-0000-000000000002','2030-01-02')->>'challenge_status'='in_progress';
      assert (select count(*)=1 from notification_due_candidates('2030-01-02 12:10+00'));
      assert (select count(*)=0 from notification_due_candidates('2030-01-02 11:59+00'));
      assert (select count(*)=0 from notification_due_candidates('2030-01-02 12:30+00'));
      assert (select count(*)=0 from notification_due_candidates('2030-01-02 12:10+00',100,
        array['00000000-0000-0000-0000-000000000001'::uuid]));
      assert (select slot='evening' from notification_due_candidates('2030-01-02 20:05+00'));
    end $$;
    insert into notification_deliveries
      (user_id,local_date,slot,timezone,language,title,body,template_key,group_key,expires_at)
      values ('00000000-0000-0000-0000-000000000002','2030-01-02','lunchtime','UTC','en',
        'Title','Body','worker_test','worker_group','2030-01-02 12:30+00')
      on conflict (user_id,local_date,slot) do nothing;
    insert into notification_deliveries
      (user_id,local_date,slot,timezone,language,title,body,template_key,group_key,expires_at)
      values ('00000000-0000-0000-0000-000000000002','2030-01-02','lunchtime','UTC','en',
        'Duplicate','Body','worker_test','worker_group','2030-01-02 12:30+00')
      on conflict (user_id,local_date,slot) do nothing;
    do $$ begin
      assert (select count(*)=1 from notification_deliveries);
      assert (select count(*)=0 from notification_due_candidates('2030-01-02 12:10+00'));
    end $$;
    update notification_preferences set timezone='America/New_York', lunchtime_time='02:30'
      where user_id='00000000-0000-0000-0000-000000000002';
    do $$ begin
      -- Spring's nonexistent 02:30 is shifted to 03:30 local time by Postgres.
      assert (select count(*)=1 from notification_due_candidates('2030-03-10 07:40+00'));
      assert notification_slot_is_due('00000000-0000-0000-0000-000000000002',
        'lunchtime','2030-03-10','America/New_York','2030-03-10 07:40+00');
    end $$;
    update notification_preferences set lunchtime_time='01:30'
      where user_id='00000000-0000-0000-0000-000000000002';
    do $$ begin
      -- Autumn's repeated hour resolves to one due instant; the unique key
      -- additionally prevents a second send if the clock repeats.
      assert (select count(*)=0 from notification_due_candidates('2030-11-03 05:40+00'));
      assert (select count(*)=1 from notification_due_candidates('2030-11-03 06:40+00'));
      assert notification_slot_is_due('00000000-0000-0000-0000-000000000002',
        'lunchtime','2030-11-03','America/New_York','2030-11-03 06:40+00');
      assert not notification_slot_is_due('00000000-0000-0000-0000-000000000002',
        'lunchtime','2030-11-03','America/New_York','2030-11-03 05:40+00');
    end $$;
    update notification_deliveries set status='submitted', submitted_at=now()-interval '16 minutes',
      device_results='[{"device_id":"test","status":"submitted","expo_ticket_id":"accepted"}]'::jsonb;
    create temporary table worker_receipt_claim as select * from claim_notification_receipts(10);
    do $$ begin
      assert (select count(*)=1 from worker_receipt_claim);
      assert (select count(*)=0 from claim_notification_receipts(10)), 'receipt claim must exclude held work';
      assert (select attempt_count=0 from notification_deliveries), 'receipt checks must not increment send attempts';
    end $$;
    update notification_deliveries set lease_expires_at=now()-interval '1 minute',
      device_results='[{"device_id":"test","status":"sending"}]'::jsonb;
    select notification_recover_expired_leases();
    do $$ begin
      assert (select status='uncertain' and not retryable and device_results->0->>'status'='uncertain'
        from notification_deliveries), 'expired send lease must not be retried';
    end $$;
    rollback;
    """
    # Apply the default-on transition after exercising the historical off-default
    # foundation, verifying the upgrade path with already-existing rows.
    defaults_sql = (ROOT / "supabase/migrations/20261217_notification_defaults_on.sql").read_text()
    defaults_sql = re.sub(r"(?im)^\s*(begin|commit);\s*$", "", defaults_sql)
    defaults_assertions = r"""
    do $$ begin
      assert (select bool_and(lunchtime_enabled and evening_enabled) from notification_preferences),
        'existing default-off rows must be enabled';
      assert not has_table_privilege('authenticated','notification_preferences','SELECT');
      assert not has_table_privilege('authenticated','notification_preferences','INSERT');
      assert not has_table_privilege('authenticated','notification_preferences','UPDATE');
      assert (select count(*)=0 from pg_policies where schemaname='public' and tablename='notification_preferences');
      assert (select not is_active from notification_devices
        where installation_id='30000000-0000-0000-0000-000000000003'), 'default change must not override denied OS permission';
    end $$;
    delete from notification_preferences where user_id='00000000-0000-0000-0000-000000000002';
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000009',repeat('d',64),1,
      'ExponentPushToken[default-on-test-device]','ios','granted','UTC','en');
    do $$ begin
      assert (select lunchtime_enabled and evening_enabled from notification_preferences
        where user_id='00000000-0000-0000-0000-000000000002'), 'released registration must create both slots on';
    end $$;
    -- Backend administrators can still pause slots. A released app refresh must
    -- preserve that internal configuration without needing a new client build.
    update notification_preferences set lunchtime_enabled=false, evening_enabled=false
      where user_id='00000000-0000-0000-0000-000000000002';
    select register_notification_device(
      '00000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000009',repeat('d',64),1,
      'ExponentPushToken[default-on-test-device]','ios','granted','UTC','th');
    do $$ begin
      assert (select not lunchtime_enabled and not evening_enabled and language='th' from notification_preferences
        where user_id='00000000-0000-0000-0000-000000000002'), 'registration must preserve backend pauses';
    end $$;
    """
    assertions = assertions.replace("    rollback;", "    reset role;\n" + defaults_sql + defaults_assertions + "    rollback;")
    cron_sql = (ROOT / "supabase/notification_cron_setup.sql").read_text()
    cron_sql = re.sub(r"(?im)^\s*(begin|commit);\s*$", "", cron_sql)
    # The local server has pgcrypto; pg_net/pg_cron are replaced by transaction-
    # local stubs to prove idle checks never enqueue a real network request.
    cron_sql = re.sub(r"(?im)^create extension if not exists (pg_cron|pg_net)[^;]*;", "", cron_sql)
    cron_fixture = r"""
    -- Local stubs test scheduling and queued HTTP content without a network call.
    do $$ begin
      if not exists(select 1 from pg_roles where rolname='postgres') then create role postgres nologin; end if;
    end $$;
    create schema extensions;
    create schema vault;
    create schema net;
    create schema cron;
    create table vault.decrypted_secrets(name text primary key, decrypted_secret text);
    insert into vault.decrypted_secrets values
      ('notification_backend_url','https://backend.test'), ('notification_cron_secret',repeat('s',64));
    create table public.notification_http_test_calls(id bigserial primary key, url text, body jsonb, headers jsonb);
    create function net.http_post(url text, body jsonb, headers jsonb, timeout_milliseconds integer)
      returns bigint language plpgsql as $f$
      declare request_id bigint;
      begin
        insert into public.notification_http_test_calls(url,body,headers) values(url,body,headers) returning id into request_id;
        return request_id;
      end $f$;
    create table cron.job(jobid bigserial primary key, jobname text unique, schedule text, command text, active boolean default true);
    create function cron.schedule(job_name text, job_schedule text, job_command text)
      returns bigint language plpgsql as $f$
      declare job_id bigint;
      begin
        insert into cron.job(jobname,schedule,command) values(job_name,job_schedule,job_command)
          on conflict(jobname) do update set schedule=excluded.schedule, command=excluded.command returning jobid into job_id;
        return job_id;
      end $f$;
    create function cron.alter_job(job_id bigint, active boolean)
      returns void language sql as $f$ update cron.job set active=$2 where jobid=$1 $f$;
    """
    cron_assertions = r"""
    do $$ begin
      assert (select not active from cron.job where jobname='pailin-notification-worker'), 'setup must leave Cron disabled';
      assert (select schedule='* * * * *' from cron.job where jobname='pailin-notification-worker');
      assert (select count(*)=0 from notification_http_test_calls), 'setup must not enqueue HTTP';
      assert not has_function_privilege('authenticated','notification_cron_has_work(uuid[],timestamptz)','EXECUTE');
      assert not has_function_privilege('anon','invoke_notification_worker_if_due(uuid[])','EXECUTE');
      assert not has_function_privilege('service_role','invoke_notification_worker_if_due(uuid[])','EXECUTE');
    end $$;
    delete from notification_deliveries;
    update notification_preferences set lunchtime_enabled=false,evening_enabled=false;
    update notification_templates set enabled=false;
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00');
      assert invoke_notification_worker_if_due(null::uuid[]) is null;
      assert (select count(*)=0 from notification_http_test_calls), 'idle check must not call Fly';
    end $$;
    insert into notification_templates(key,group_key,slot,kind,title_en,body_en,enabled) values
      ('gate_lunch','gate_lunch','lunchtime','streak_continue','Title','Body',true),
      ('gate_evening','gate_evening','evening','streak_continue','Title','Body',true);
    update notification_preferences set timezone='UTC',lunchtime_enabled=true,evening_enabled=true,
      lunchtime_time='12:00',evening_time='20:00' where user_id='00000000-0000-0000-0000-000000000002';
    update public.users set last_checkin_date='2030-01-01' where id='00000000-0000-0000-0000-000000000002';
    update daily_challenge_sessions set status='in_progress' where user_id='00000000-0000-0000-0000-000000000002'
      and challenge_date='2030-01-02';
    do $$ begin
      assert notification_cron_has_work(array['00000000-0000-0000-0000-000000000002'::uuid],'2030-01-02 12:10+00');
      assert not notification_cron_has_work(array[]::uuid[],'2030-01-02 12:10+00'), 'empty scope must fail closed';
      assert not notification_cron_has_work(array['00000000-0000-0000-0000-000000000001'::uuid],'2030-01-02 12:10+00'), 'other users must not wake the test worker';
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 11:59+00');
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:30+00');
    end $$;
    update notification_templates set enabled=false where key in ('gate_lunch','gate_evening');
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00'), 'disabled copy must not wake Fly';
    end $$;
    update notification_templates set enabled=true where key in ('gate_lunch','gate_evening');
    update notification_devices set is_active=false where user_id='00000000-0000-0000-0000-000000000002';
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00'), 'no active installation must not wake Fly';
    end $$;
    update notification_devices set is_active=true where user_id='00000000-0000-0000-0000-000000000002'
      and expo_push_token is not null and permission_status in ('granted','provisional');
    update public.users set last_checkin_date='2030-01-02' where id='00000000-0000-0000-0000-000000000002';
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00'), 'earned streak must not wake Fly';
      assert notification_cron_has_work(null::uuid[],'2030-01-02 20:10+00'), 'lesson-earned streak must not suppress evening';
    end $$;
    update daily_challenge_sessions set status='completed' where user_id='00000000-0000-0000-0000-000000000002'
      and challenge_date='2030-01-02';
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 20:10+00'), 'completed challenge must not wake Fly';
    end $$;
    update notification_preferences set lunchtime_enabled=false,evening_enabled=false;
    insert into notification_deliveries(user_id,local_date,slot,timezone,language,title,body,template_key,group_key,
      expires_at,available_at,status,retryable) values
      ('00000000-0000-0000-0000-000000000002','2030-01-02','lunchtime','UTC','en','Title','Body','gate_lunch','gate_lunch',
       '2030-01-02 12:30+00','2030-01-02 12:00+00','pending',false);
    do $$ begin
      assert notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00'), 'queued delivery needs a worker even if settings changed';
    end $$;
    update notification_deliveries set status='failed',retryable=false;
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00'), 'terminal failures are not work';
    end $$;
    update notification_deliveries set retryable=true,available_at='2030-01-02 12:20+00';
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:10+00');
      assert notification_cron_has_work(null::uuid[],'2030-01-02 12:21+00'), 'due retries must wake Fly';
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:31+00'), 'expired retries must not wake Fly';
    end $$;
    update notification_deliveries set status='submitted',retryable=false,submitted_at='2030-01-02 12:00+00',
      device_results='[{"status":"submitted","expo_ticket_id":"ticket-a"}]'::jsonb;
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:14+00');
      assert notification_cron_has_work(null::uuid[],'2030-01-02 12:15+00'), 'receipt check must wake Fly';
    end $$;
    update notification_deliveries set receipt_checked_at='2030-01-02 12:15+00';
    do $$ begin
      assert not notification_cron_has_work(null::uuid[],'2030-01-02 12:20+00');
      assert notification_cron_has_work(null::uuid[],'2030-01-02 12:30+00');
    end $$;
    update notification_deliveries set status='processing',claim_token=gen_random_uuid(),claimed_at=now()-interval '3 minutes',
      lease_expires_at=now()-interval '1 minute',device_results='[{"status":"sending"}]'::jsonb;
    do $$ begin
      assert invoke_notification_worker_if_due(null::uuid[]) is null;
      assert (select status='uncertain' from notification_deliveries), 'expired send should recover inside Postgres';
      assert (select count(*)=0 from notification_http_test_calls), 'housekeeping alone must not wake Fly';
    end $$;
    update notification_deliveries set status='pending',device_results='[]'::jsonb,available_at=now()-interval '1 minute',
      expires_at=now()+interval '20 minutes';
    do $$ begin
      assert invoke_notification_worker_if_due() is null, 'no implicit broad rollout';
      assert invoke_notification_worker_if_due(array['00000000-0000-0000-0000-000000000002'::uuid]) is not null;
      assert (select count(*)=1 from notification_http_test_calls);
      assert (select url='https://backend.test/api/internal/notifications/tick' and body='{}'::jsonb
        and not headers ? 'Authorization' and length(headers->>'X-Notification-Signature')=64
        and position(repeat('s',64) in headers::text)=0 from notification_http_test_calls), 'HTTP queue must contain signature, never secret';
    end $$;
    """
    assertions = assertions.replace("    rollback;", cron_fixture + cron_sql + cron_assertions + "    rollback;")
    result = subprocess.run([psql, url, "-X", "-v", "ON_ERROR_STOP=1"],
                            input=fixture + "\n".join(migrations) + assertions,
                            text=True, capture_output=True, timeout=90)
    assert result.returncode == 0, result.stderr
