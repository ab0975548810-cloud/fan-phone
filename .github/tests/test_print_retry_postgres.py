"""The production partial unique index permits only one active retry attempt."""
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import psycopg
from psycopg import sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from postgres_data import PostgresData
from print_store import PrintConflict, PrintStore


DSN = os.environ["TEST_POSTGRES_DSN"]
ORDER_ID = "retry-concurrency-fixture"


def insert_attempt(job_id):
    try:
        with psycopg.connect(DSN) as db:
            db.execute("""insert into public.print_jobs
                (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state)
                values (%s,%s,2,'fixture.png',%s,'PREPARED')""",
                       (job_id, ORDER_ID, "nonce-" + job_id))
        return True
    except UniqueViolation:
        return False


with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_jobs where order_id=%s", (ORDER_ID,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state)
        values (%s,%s,1,'fixture.png','old-nonce','FAILED')""",
               (str(uuid.uuid4()), ORDER_ID))

ids = [str(uuid.uuid4()), str(uuid.uuid4())]
with ThreadPoolExecutor(max_workers=2) as pool:
    results = list(pool.map(insert_attempt, ids))
assert sum(results) == 1, results

with psycopg.connect(DSN) as db:
    rows = db.execute("select attempt_no,state from public.print_jobs where order_id=%s order by attempt_no",
                      (ORDER_ID,)).fetchall()
assert rows == [(1, "FAILED"), (2, "PREPARED")], rows

# A reconciled retry cannot adopt the old attempt's vendor task id.
with psycopg.connect(DSN) as db:
    jobs = db.execute("select id,attempt_no from public.print_jobs where order_id=%s order by attempt_no",
                      (ORDER_ID,)).fetchall()
    db.execute("update public.print_jobs set vendor_taskid='old-attempt-task' where id=%s", (jobs[0][0],))
try:
    with psycopg.connect(DSN) as db:
        db.execute("update public.print_jobs set vendor_taskid='old-attempt-task' where id=%s", (jobs[1][0],))
except UniqueViolation:
    pass
else:
    raise AssertionError("vendor_taskid unique constraint accepted a cross-attempt collision")
with psycopg.connect(DSN) as db:
    assert db.execute("select vendor_taskid from public.print_jobs where id=%s", (jobs[1][0],)).fetchone() == (None,)

# Production's partial unique index proves why a superseded callback must be
# audit-only: reviving attempt #1 while #2 is PREPARED is rejected.
try:
    with psycopg.connect(DSN) as db:
        db.execute("update public.print_jobs set state='PRINTING' where id=%s", (jobs[0][0],))
except UniqueViolation:
    pass
else:
    raise AssertionError("partial unique index accepted two active attempts")

# The production RPC atomically records physical evidence and quarantines the
# new attempt. Once evidence commits first, send claim must fail closed.
with psycopg.connect(DSN) as db:
    callback_result = db.execute(
        "select public.apply_print_callback_safely(%s,'1','late physical')",
        (jobs[0][0],),
    ).fetchone()[0]
assert callback_result["superseded"] is True, callback_result
with psycopg.connect(DSN) as db:
    blocked_claim = db.execute(
        "select public.claim_print_send_if_safe(%s,'new-nonce',now()+interval '1 day','device')",
        (jobs[1][0],),
    ).fetchone()[0]
assert blocked_claim == {"ok": False, "code": "REPRINT_REQUIRED"}, blocked_claim
with psycopg.connect(DSN) as db:
    states = db.execute("""select attempt_no,state,vendor_raw_status,ambiguous_operation,
                                  started_at is not null
                           from public.print_jobs where order_id=%s order by attempt_no""",
                        (ORDER_ID,)).fetchall()
assert states == [
    (1, "FAILED", "1", None, True),
    (2, "CANCELED", None, "prior_attempt_activity", False),
], states

# Quarantined reconcile may add raw/timestamp audit, but cannot clear the
# quarantine or restore workflow state.
with psycopg.connect(DSN) as db:
    quarantined_reconcile = db.execute(
        "select public.apply_print_reconcile_safely(%s,true,%s,'1','printing audit',false)",
        (jobs[1][0], "quarantine-reconcile-task"),
    ).fetchone()[0]
assert quarantined_reconcile["code"] == "RECONCILE_REQUIRED", quarantined_reconcile
assert quarantined_reconcile["quarantined"] is True, quarantined_reconcile
with psycopg.connect(DSN) as db:
    quarantined_row = db.execute("""select state,ambiguous_operation,vendor_raw_status,
                                           started_at is not null
                                    from public.print_jobs where id=%s""",
                                 (jobs[1][0],)).fetchone()
assert quarantined_row == ("CANCELED", "prior_attempt_activity", "1", True), quarantined_row

# Explicit operator reprint is a separate audited path: it copies the immutable
# completed snapshot, permits exactly that new attempt to send, and replays the
# same request without creating another attempt.
manual_order = "manual-reprint-postgres-fixture"
manual_old = str(uuid.uuid4())
manual_key = "manual-reprint-postgres-000001"
manual_hash = "a" * 64
with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_requests where request_key like 'manual-reprint-postgres-%'")
    db.execute("delete from public.print_jobs where order_id=%s", (manual_order,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,sku_id,vendor_taskid,artwork_path,artwork_sha256,
         artwork_token_nonce,profile_complete,width_mm,height_mm,left_mm,top_mm,
         copies,spot_color,channel,angle,state,vendor_raw_status,sent_at,
         started_at,completed_at)
        values (%s,%s,1,'sku-original','vendor-old','original.png',%s,'old-nonce',
                true,80,160,1.5,2.5,2,'','1',0,'COMPLETED','2',now(),now(),now())""",
        (manual_old, manual_order, "b" * 64))
    args = (manual_order, manual_key, manual_hash, "fixture-clerk", "已完成",
            '{"artwork_token_nonce":"new-nonce"}', False)
    first = db.execute("select public.authorize_manual_reprint(%s,%s,%s,%s,%s,%s::jsonb,%s)",
                       args).fetchone()[0]
    replay = db.execute("select public.authorize_manual_reprint(%s,%s,%s,%s,%s,%s::jsonb,%s)",
                        args).fetchone()[0]
assert first["ok"] and replay["ok"] and replay["replay"], (first, replay)
assert first["job"]["id"] == replay["job"]["id"], (first, replay)
with psycopg.connect(DSN) as db:
    copied = db.execute("""select attempt_no,artwork_path,artwork_sha256,sku_id,
        width_mm,height_mm,left_mm,top_mm,copies,spot_color,channel,angle,state
        from public.print_jobs where id=%s""", (first["job"]["id"],)).fetchone()
    event = db.execute("""select event_type,payload_json->>'actor'
        from public.print_events where event_key=%s""",
        ("manual-reprint:" + manual_key,)).fetchone()
assert copied == (2, "original.png", "b" * 64, "sku-original", 80, 160, 1.5,
                  2.5, 2, "", "1", 0, "PREPARED"), copied
assert event == ("MANUAL_REPRINT_AUTHORIZED", "fixture-clerk"), event
with psycopg.connect(DSN) as db:
    manual_claim = db.execute("""select public.claim_manual_reprint_send_if_safe(
        %s,'send-nonce',now()+interval '1 day','device')""",
        (first["job"]["id"],)).fetchone()[0]
assert manual_claim["ok"] and manual_claim["job"]["state"] == "SENDING", manual_claim

# A fresh operator key may create a new independent task after UNKNOWN;
# the old unresolved task remains unchanged.
unknown_order = "manual-reprint-unknown-postgres"
with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_jobs where order_id=%s", (unknown_order,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,ambiguous_operation)
        values (%s,%s,1,'unknown.png','unknown','UNKNOWN','receiveTask')""",
        (str(uuid.uuid4()), unknown_order))
    db.execute("""update public.print_jobs set sku_id='sku', artwork_sha256=%s,
        profile_complete=true,width_mm=80,height_mm=160,left_mm=1,top_mm=2,
        copies=1,spot_color='',channel='1',angle=0 where order_id=%s""", ('d'*64,unknown_order))
    blocked = db.execute("""select public.authorize_manual_reprint(
        %s,%s,%s,'fixture-clerk','待處理','{}'::jsonb,false)""",
        (unknown_order, "manual-reprint-postgres-unknown-01", "c" * 64)).fetchone()[0]
assert blocked['ok'] and blocked['job']['attempt_no']==2, blocked
assert blocked['job']['manual_independent'] is True
with psycopg.connect(DSN) as db:
    assert db.execute('select state from public.print_jobs where order_id=%s and attempt_no=1',
                      (unknown_order,)).fetchone()[0]=='UNKNOWN'



def assert_reconcile_timestamp_sticky(index, first_status, final_status, timestamp_column):
    order_id = f"reconcile-sticky-timestamp-{index}"
    job_id = str(uuid.uuid4())
    taskid = f"reconcile-sticky-task-{index}"
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))
        db.execute("""insert into public.print_jobs
            (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,vendor_taskid)
            values (%s,%s,1,'fixture.png','sticky','QUEUED',%s)""",
                   (job_id, order_id, taskid))
        first = db.execute(
            "select public.apply_print_reconcile_safely(%s,true,%s,%s,'first audit',false)",
            (job_id, taskid, first_status),
        ).fetchone()[0]
    assert first["job"][timestamp_column] is not None, first
    timestamp_value = first["job"][timestamp_column]
    with psycopg.connect(DSN) as db:
        later = db.execute(
            "select public.apply_print_reconcile_safely(%s,true,%s,%s,'later terminal',false)",
            (job_id, taskid, final_status),
        ).fetchone()[0]
        blocked = db.execute(
            "select public.claim_print_send_if_safe(%s,'blocked',now()+interval '1 day','device')",
            (job_id,),
        ).fetchone()[0]
    assert later["job"][timestamp_column] == timestamp_value, later
    assert later["job"]["state"] == "FAILED", later
    assert blocked == {"ok": False, "code": "REPRINT_REQUIRED"}, blocked


assert_reconcile_timestamp_sticky(1, "1", "4", "started_at")
assert_reconcile_timestamp_sticky(2, "2", "4", "completed_at")

cancel_order_id = "reconcile-canceled-timestamp"
cancel_job_id = str(uuid.uuid4())
with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_jobs where order_id=%s", (cancel_order_id,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,vendor_taskid)
        values (%s,%s,1,'fixture.png','cancel-sticky','QUEUED','cancel-sticky-task')""",
               (cancel_job_id, cancel_order_id))
    canceled = db.execute(
        "select public.apply_print_reconcile_safely(%s,true,'cancel-sticky-task','3','canceled audit',false)",
        (cancel_job_id,),
    ).fetchone()[0]
assert canceled["job"]["state"] == "CANCELED", canceled
assert canceled["job"]["canceled_at"] is not None, canceled


def race_atomic_send_and_callback(index):
    order_id = f"retry-order-lock-{index}"
    old_id, latest_id = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))
        db.execute("""insert into public.print_jobs
            (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,vendor_taskid)
            values (%s,%s,1,'fixture.png','old','FAILED',%s),
                   (%s,%s,2,'fixture.png','latest','PREPARED',null)""",
                   (old_id, order_id, f"old-race-task-{index}", latest_id, order_id))
    barrier = threading.Barrier(2)

    def claim():
        with psycopg.connect(DSN) as db:
            barrier.wait()
            return db.execute(
                "select public.claim_print_send_if_safe(%s,%s,now()+interval '1 day','device')",
                (latest_id, f"race-nonce-{index}"),
            ).fetchone()[0]

    def callback():
        with psycopg.connect(DSN) as db:
            barrier.wait()
            return db.execute(
                "select public.apply_print_callback_safely(%s,'1','concurrent physical')",
                (old_id,),
            ).fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim_result, callback_result = list(pool.map(lambda fn: fn(), (claim, callback)))
    assert callback_result["superseded"] is True, callback_result
    assert claim_result.get("ok") is True or claim_result == {
        "ok": False, "code": "REPRINT_REQUIRED"
    }, claim_result
    with psycopg.connect(DSN) as db:
        rows = db.execute("""select attempt_no,state,vendor_raw_status,
                                    ambiguous_operation,started_at is not null
                             from public.print_jobs where order_id=%s order by attempt_no""",
                          (order_id,)).fetchall()
    assert rows[0] == (1, "FAILED", "1", None, True), rows
    assert rows[1][1] in ("CANCELED", "UNKNOWN"), rows
    assert rows[1][3] == "prior_attempt_activity", rows


for race_index in range(12):
    race_atomic_send_and_callback(race_index)


def race_atomic_reconcile_and_callback(index):
    order_id = f"reconcile-order-lock-{index}"
    old_id, latest_id = str(uuid.uuid4()), str(uuid.uuid4())
    latest_taskid = f"reconcile-new-task-{index}"
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))
        db.execute("""insert into public.print_jobs
            (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,vendor_taskid)
            values (%s,%s,1,'fixture.png','old','FAILED',%s),
                   (%s,%s,2,'fixture.png','latest','QUEUED',%s)""",
                   (old_id, order_id, f"reconcile-old-task-{index}",
                    latest_id, order_id, latest_taskid))
    barrier = threading.Barrier(2)

    def reconcile():
        with psycopg.connect(DSN) as db:
            barrier.wait()
            return db.execute(
                "select public.apply_print_reconcile_safely(%s,true,%s,'0','queued',false)",
                (latest_id, latest_taskid),
            ).fetchone()[0]

    def callback():
        with psycopg.connect(DSN) as db:
            barrier.wait()
            return db.execute(
                "select public.apply_print_callback_safely(%s,'1','late physical during reconcile')",
                (old_id,),
            ).fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        reconcile_result, callback_result = list(pool.map(
            lambda fn: fn(), (reconcile, callback)))
    assert callback_result["superseded"] is True, callback_result
    with psycopg.connect(DSN) as db:
        rows = db.execute("""select attempt_no,state,vendor_raw_status,
                                    ambiguous_operation,last_error,started_at is not null
                             from public.print_jobs where order_id=%s order by attempt_no""",
                          (order_id,)).fetchall()
    assert rows[0][0:4] == (1, "FAILED", "1", None), rows
    assert rows[0][5] is True, rows
    assert rows[1][1] == "UNKNOWN", rows
    assert rows[1][3] == "prior_attempt_activity", rows
    assert "人工查核" in rows[1][4], rows
    if reconcile_result.get("quarantined"):
        assert reconcile_result["code"] == "RECONCILE_REQUIRED", reconcile_result


for race_index in range(12):
    race_atomic_reconcile_and_callback(race_index)



# Unknown vendor task accepted by API, missing in Ruiyin pending queue. An
# operator confirmation transitions UNKNOWN -> CANCELED atomically, without
# deleting the prior vendor ID, and only a distinct new attempt may be sent.
CONFIRMATION = "VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"
ACK_RPC = "select public.attest_print_unknown_missing(%s,%s,%s,%s,%s)"


def operator_unknown_fixture(label):
    order_id = "operator-unknown-" + label
    job_id = str(uuid.uuid4())
    taskid = "old-operator-task-" + label
    with psycopg.connect(DSN) as db:
        db.execute("""insert into public.print_jobs
          (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,
           vendor_taskid,sent_at,reconcile_count,last_reconciled_at,vendor_raw_status)
          values (%s,%s,1,'fixture.png','old-token','UNKNOWN',%s,now(),2,now(),'0')""",
                   (job_id,order_id,taskid))
    return order_id,job_id,taskid


operator_order,operator_id,operator_task=operator_unknown_fixture("audit")
with psycopg.connect(DSN) as db:
    first = db.execute(ACK_RPC,(
        operator_id,"manual-operator-retry-0001",operator_task,
        "authenticated_admin",CONFIRMATION)).fetchone()[0]
    second = db.execute(ACK_RPC,(
        operator_id,"manual-operator-retry-0001",operator_task,
        "authenticated_admin",CONFIRMATION)).fetchone()[0]
    bad_key = db.execute(ACK_RPC,(
        operator_id,"manual-operator-retry-0001","wrong-task",
        "authenticated_admin",CONFIRMATION)).fetchone()[0]
    rows = db.execute("""select event_type,payload_json->>'vendor_taskid',created_at
        from public.print_events where job_id=%s""",(operator_id,)).fetchall()
    old = db.execute("""select state,vendor_taskid,vendor_raw_status,
        ambiguous_operation, canceled_at is not null from public.print_jobs where id=%s""",
        (operator_id,)).fetchone()
assert first["ok"] is True and first["replay"] is False, first
assert second["ok"] is True and second["replay"] is True, second
assert bad_key == {"ok":False,"code":"IDEMPOTENCY_CONFLICT"},bad_key
assert len(rows)==1 and rows[0][0:2]==("OPERATOR_CONFIRMED_MISSING",operator_task),rows
assert old==("CANCELED",operator_task,"0","operator_confirmed_missing",True),old

# A late callback from the old confirmed-missing vendor task still quarantines
# the new attempt under the existing callback/claim advisory lock contract.
new_id=str(uuid.uuid4())
with psycopg.connect(DSN) as db:
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state)
        values (%s,%s,2,'fixture.png','retry-token','PREPARED')""",
       (new_id,operator_order))
    callback=db.execute("select public.apply_print_callback_safely(%s,'1','unexpected printing')",
                        (operator_id,)).fetchone()[0]
    denied=db.execute("select public.claim_print_send_if_safe(%s,'new-token',now()+interval '1 day','device')",
                      (new_id,)).fetchone()[0]
    recent=db.execute("""select state,ambiguous_operation from public.print_jobs where id=%s""",
                      (new_id,)).fetchone()
assert callback["superseded"] is True,callback
assert denied=={"ok":False,"code":"REPRINT_REQUIRED"},denied
assert recent==("CANCELED","prior_attempt_activity"),recent


def race_operator_attestation_vs_physical_callback(idx):
    order_id,job_id,taskid=operator_unknown_fixture("race-"+str(idx))
    barrier=threading.Barrier(2)
    def manual_ack():
        barrier.wait()
        with psycopg.connect(DSN) as db:
            return db.execute(ACK_RPC,(
                job_id, "race-operator-"+str(idx)+"-00000000",
                taskid,"authenticated_admin",CONFIRMATION)).fetchone()[0]
    def late_callback():
        barrier.wait()
        with psycopg.connect(DSN) as db:
            return db.execute(
                "select public.apply_print_callback_safely(%s,'1','printing')",
                (job_id,)).fetchone()[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        ack,callback=list(pool.map(lambda fn: fn(),(manual_ack,late_callback)))
    assert callback["ok"] is True,callback
    with psycopg.connect(DSN) as db:
        old=db.execute("""select state,started_at is not null,vendor_taskid,
            vendor_raw_status from public.print_jobs where id=%s""",(job_id,)).fetchone()
        count=db.execute("""select count(*) from public.print_events
            where job_id=%s and event_type='OPERATOR_CONFIRMED_MISSING'""",
            (job_id,)).fetchone()[0]
    assert old[1] is True and old[2] == taskid and old[3] == "1",old
    if ack["ok"]:
        assert old[0]=="CANCELED" and count==1,(ack,old,count)
    else:
        assert ack["code"] in ("REPRINT_REQUIRED","RECONCILE_REQUIRED"),ack
        assert count==0,(ack,count)


for race_index in range(8):
    race_operator_attestation_vs_physical_callback(race_index)

# No exact Task ID, no reconciliation or any physical activity means no ack.
no_reconcile_order,no_reconcile_id,no_reconcile_task=operator_unknown_fixture("no-reconcile")
with psycopg.connect(DSN) as db:
    db.execute("update public.print_jobs set last_reconciled_at=null,reconcile_count=0 where id=%s",
               (no_reconcile_id,))
    rejected=db.execute(ACK_RPC,(
        no_reconcile_id,"operator-reconcile-required",no_reconcile_task,
        "authenticated_admin",CONFIRMATION)).fetchone()[0]
assert rejected=={"ok":False,"code":"RECONCILE_REQUIRED"},rejected
print("PRINT_OPERATOR_UNKNOWN_ATTESTATION_ATOMIC_OK")

class _Result:
    def __init__(self, data):
        self.data = data


class _PostgresTableQuery:
    """Small PostgREST-shaped adapter for exercising the real PrintStore path."""

    def __init__(self, table):
        if table not in ("print_jobs", "print_handoffs", "print_events"):
            raise AssertionError(f"unexpected test table: {table}")
        self.table = table
        self.filters = []
        self.ordering = None
        self.row_limit = None
        self.insert_row = None

    def select(self, _columns):
        return self

    def eq(self, name, value):
        self.filters.append((name, value))
        return self

    def in_(self, name, values):
        self.filters.append((name, list(values)))
        return self

    def order(self, name, desc=False):
        self.ordering = (name, bool(desc))
        return self

    def limit(self, value):
        self.row_limit = int(value)
        return self

    def insert(self, row):
        self.insert_row = dict(row)
        return self

    def execute(self):
        with psycopg.connect(DSN, row_factory=dict_row) as db:
            if self.insert_row is not None:
                names = list(self.insert_row)
                query = sql.SQL("insert into public.{} ({}) values ({}) returning *").format(
                    sql.Identifier(self.table),
                    sql.SQL(",").join(map(sql.Identifier, names)),
                    sql.SQL(",").join(sql.Placeholder() for _ in names),
                )
                row = db.execute(query, [self.insert_row[name] for name in names]).fetchone()
                return _Result([dict(row)])
            query = sql.SQL("select * from public.{}").format(sql.Identifier(self.table))
            params = []
            if self.filters:
                clauses = []
                for name, value in self.filters:
                    clauses.append(sql.SQL("{} = ANY({})" if isinstance(value, list) else "{} = {}").format(
                        sql.Identifier(name), sql.Placeholder()))
                    params.append(value)
                query += sql.SQL(" where ") + sql.SQL(" and ").join(clauses)
            if self.ordering:
                name, desc = self.ordering
                query += sql.SQL(" order by {} {}").format(
                    sql.Identifier(name), sql.SQL("desc" if desc else "asc"))
            if self.row_limit is not None:
                query += sql.SQL(" limit {} ").format(sql.Literal(self.row_limit))
            rows = db.execute(query, params).fetchall()
            return _Result([dict(row) for row in rows])


class _PostgresRpcQuery:
    ALLOWED = {
        "apply_print_callback_safely": (
            "p_job_id", "p_status", "p_message"),
        "claim_print_send_if_safe": (
            "p_job_id", "p_artwork_token_nonce",
            "p_artwork_token_expires_at", "p_device_id"),
        "authorize_manual_reprint": (
            "p_order_id", "p_request_key", "p_request_hash", "p_actor",
            "p_order_status", "p_seed", "p_handoff_review"),
        "claim_manual_reprint_send_if_safe": (
            "p_job_id", "p_artwork_token_nonce",
            "p_artwork_token_expires_at", "p_device_id"),
    }

    def __init__(self, name, params):
        if name not in self.ALLOWED:
            raise AssertionError(f"unexpected test RPC: {name}")
        self.name = name
        self.params = params

    def execute(self):
        names = self.ALLOWED[self.name]
        query = sql.SQL("select public.{}({})").format(
            sql.Identifier(self.name),
            sql.SQL(",").join(sql.Placeholder() for _ in names),
        )
        with psycopg.connect(DSN) as db:
            value = db.execute(query, [self.params[name] for name in names]).fetchone()[0]
        return _Result(value)


class _PostgresSupabaseAdapter:
    def table(self, name):
        return _PostgresTableQuery(name)

    def rpc(self, name, params):
        return _PostgresRpcQuery(name, params)


def race_real_create_job_and_callback(adapter, index, status, first=None):
    """Race the production store service path, not only raw SQL constraints."""
    order_id = f"create-job-callback-race-{index}"
    old_id = str(uuid.uuid4())
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))
        db.execute("""insert into public.print_jobs
            (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,vendor_taskid)
            values (%s,%s,1,'fixture.png','old','FAILED',%s)""",
                   (old_id, order_id, f"create-race-old-task-{index}"))

    store = PrintStore(SimpleNamespace(USE_SUPABASE=True, SUPABASE=adapter))
    barrier = threading.Barrier(2)

    def create_retry():
        if first is None:
            barrier.wait(timeout=5)
        try:
            return store.create_job(
                {"id": order_id, "print_path": "fixture.png"},
                "", None, "0" * 64, f"create-race-nonce-{index}",
            )
        except PrintConflict as exc:
            assert status == "2" and exc.code == "REPRINT_REQUIRED"
            return None

    def physical_callback():
        if first is None:
            barrier.wait(timeout=5)
        return store.apply_task_callback(old_id, status, "physical activity at retry creation")

    if first == "callback":
        callback_result = physical_callback()
        create_result = create_retry()
    elif first == "prepare":
        create_result = create_retry()
        callback_result = physical_callback()
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            retry_future = pool.submit(create_retry)
            callback_future = pool.submit(physical_callback)
            create_result = retry_future.result()
            callback_result = callback_future.result()

    assert isinstance(callback_result.get("job"), dict), callback_result
    with psycopg.connect(DSN, row_factory=dict_row) as db:
        rows = [dict(row) for row in db.execute("""select * from public.print_jobs
            where order_id=%s order by attempt_no""", (order_id,)).fetchall()]
    physical_at = "started_at" if status == "1" else "completed_at"
    assert rows[0][physical_at] is not None, rows
    assert rows[0]["vendor_raw_status"] == status, rows
    assert len(rows) in (1, 2), rows
    if first == "callback":
        assert len(rows) == 1, rows
    elif first == "prepare":
        assert len(rows) == 2, rows
    if create_result is None:
        assert status == "2" and len(rows) == 1, rows
    else:
        assert str(rows[-1]["id"]) == create_result["id"], (rows, create_result)
    if len(rows) == 2:
        assert rows[1]["state"] in ("CANCELED", "UNKNOWN"), rows
        assert rows[1]["ambiguous_operation"] == "prior_attempt_activity", rows

    latest = rows[-1]
    claim = store.claim_send_if_safe(
        latest["id"], nonce=f"blocked-after-create-race-{index}",
        expires_at="2099-01-01T00:00:00+00:00", device_id="test-device")
    assert claim == {"ok": False, "code": "REPRINT_REQUIRED"}, (rows, claim)
    with psycopg.connect(DSN) as db:
        sending = db.execute("""select count(*) from public.print_jobs
            where order_id=%s and state='SENDING'""", (order_id,)).fetchone()[0]
    assert sending == 0, rows
    assert not any(row["state"] == "PREPARED" for row in rows), rows
    assert rows[-1]["state"] in ("CANCELED", "UNKNOWN", "PRINTING", "COMPLETED"), rows


def verify_prepare_waits_for_callback_lock(adapter):
    order_id = "prepare-advisory-lock-" + uuid.uuid4().hex
    store = PrintStore(SimpleNamespace(USE_SUPABASE=True, SUPABASE=adapter))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(DSN) as holder:
            holder.execute(
                "select pg_advisory_xact_lock(hashtextextended('benfuwan:print-order:' || %s, 0))",
                (order_id,),
            )
            request = pool.submit(store.create_job,
                                  {"id": order_id, "print_path": "fixture.png"},
                                  "", None, "0" * 64, "qa-" + uuid.uuid4().hex)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not request.done():
                waiting = holder.execute("""
                    select exists (
                        select from pg_locks h
                        join pg_locks w using (locktype, database, classid, objid, objsubid)
                        where h.pid=pg_backend_pid() and h.locktype='advisory'
                            and h.granted and not w.granted
                    )
                """).fetchone()[0]
                if waiting:
                    break
                time.sleep(.02)
            else:
                raise AssertionError("Print preparation did not wait for the callback order lock")
            assert holder.execute(
                "select count(*) from public.print_jobs where order_id=%s", (order_id,)
            ).fetchone()[0] == 0
        assert request.result(timeout=5)["state"] == "PREPARED"
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))


# Exercise the actual production adapter, not the compatibility shim.
adapter = PostgresData(os.environ.get("TEST_PRINT_APP_DSN", DSN))
try:
    # The bounded native claim uses the production app role. A pre-activation
    # row is not leased, changed, or allowed to block the first new order.
    activation = 2000000000
    old_id = "auto-activation-old-" + uuid.uuid4().hex
    new_id = "auto-activation-new-" + uuid.uuid4().hex
    with psycopg.connect(DSN) as db:
        for order_id, stamp in ((old_id, activation - 1), (new_id, activation)):
            db.execute("""INSERT INTO public.orders
                (id,customer_name,payment_method,model_id,model_name,style_id,style_name,
                 unit_price,quantity,total,status,created_at_unix)
                VALUES (%s,'fixture','cash','m','m','s','s',100,1,100,'待處理',%s)
                """, (order_id, stamp))
            db.execute("""INSERT INTO public.print_handoffs
                (order_id,request_key,marker_version,state)
                VALUES (%s,%s,'auto-print-handoff-v1','PENDING')""",
                (order_id, order_id))
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: adapter.claim_print_handoffs_since(activation, 1, 60), range(2)))
    assert [row["order_id"] for batch in claims for row in batch] == [new_id], claims
    with psycopg.connect(DSN) as db:
        assert db.execute("SELECT state,attempt_count,lease_token FROM public.print_handoffs WHERE order_id=%s",
                          (old_id,)).fetchone() == ("PENDING", 0, None)
        db.execute("DELETE FROM public.orders WHERE id=ANY(%s)", ([old_id, new_id],))
    verify_prepare_waits_for_callback_lock(adapter)
    for i, (first, status) in enumerate(
        (("callback", "1"), ("callback", "2"), ("prepare", "1"), ("prepare", "2"))
    ):
        race_real_create_job_and_callback(adapter, i, status, first)
    for i in range(4, 64):
        race_real_create_job_and_callback(adapter, i, "1" if i % 2 else "2")
finally:
    adapter.pool.close()
print("PRINT_RETRY_POSTGRES_CONCURRENCY_OK")


# Exercise the production service guard against authoritative PostgreSQL rows.
from print_center import PrintService, PrintError
review_id = "review-backend-guard"
with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_handoffs where order_id=%s", (review_id,))
    db.execute("""insert into public.orders
        (id,customer_name,payment_method,model_id,model_name,style_id,style_name,
         unit_price,quantity,total,status,created_at_unix)
        values (%s,'fixture','cash','m','m','s','s',100,1,100,'待處理',1)
        on conflict (id) do nothing""", (review_id,))
    db.execute("""insert into public.print_handoffs
        (order_id,request_key,marker_version,state)
        values (%s,'review-backend-key','legacy-auto-print-v1','REVIEW')""", (review_id,))
module = SimpleNamespace(USE_SUPABASE=True, SUPABASE=_PostgresSupabaseAdapter())
service = PrintService(module, client=SimpleNamespace())
assert service.store.handoffs_for_orders([review_id])[review_id]["state"] == "REVIEW"
for operation in (lambda: service.prepare(review_id, "review-prepare-key"),
                  lambda: service._assert_no_prior_physical_activity(review_id)):
    try:
        operation()
        raise AssertionError("historical REVIEW bypassed")
    except PrintError as exc:
        assert exc.code == "HANDOFF_REVIEW_REQUIRED", exc.code
assert service.store.jobs_for_order(review_id) == []
print("HISTORICAL_REVIEW_POSTGRES_SERVICE_GUARD_OK")

# Read-only order-card gate uses the production service and real PG attempt rows.
from unittest.mock import patch

def order_resend_postgres_test():
    order_id = "order-card-resend-pg"
    job_id = str(uuid.uuid4())
    module = SimpleNamespace(USE_SUPABASE=True, SUPABASE=_PostgresSupabaseAdapter(),
        commerce=SimpleNamespace(store=SimpleNamespace(order=lambda oid: {
            "id": oid, "status": "待處理", "print_path": "fixture.png"})))
    vendor = SimpleNamespace(ready=True, get_all_tasks=lambda: {"data": []})
    service = PrintService(module, client=vendor)
    with psycopg.connect(DSN) as db:
        db.execute("delete from public.print_jobs where order_id=%s", (order_id,))
    with patch.dict(os.environ, {"PRINT_ARTWORK_TOKEN_SECRET": "test" * 16,
                               "PRINT_PUBLIC_BASE_URL": "https://isolated.invalid"}):
        assert service.check_order_resend(order_id)["action"] == "prepare"
        with psycopg.connect(DSN) as db:
            db.execute("""insert into public.print_jobs
                (id,order_id,attempt_no,artwork_path,artwork_token_nonce,state)
                values (%s,%s,1,'fixture.png','resend-test','FAILED')""", (job_id,order_id))
        checked = service.check_order_resend(order_id)
        assert checked["action"] == "retry" and str(checked["job_id"]) == job_id, checked
        for column, value, expected in (
            ("vendor_taskid", "old-vendor-task", "VENDOR_TASK_STILL_EXISTS"),
            ("started_at", "2026-01-01T00:00:00Z", "REPRINT_REQUIRED"),
            ("completed_at", "2026-01-01T00:00:00Z", "REPRINT_REQUIRED"),
        ):
            with psycopg.connect(DSN) as db:
                db.execute(sql.SQL("update public.print_jobs set {}=%s where id=%s").format(sql.Identifier(column)), (value, job_id))
            try:
                service.check_order_resend(order_id)
                raise AssertionError("unsafe resend allowed")
            except PrintError as exc:
                assert exc.code == expected, exc.code
            with psycopg.connect(DSN) as db:
                db.execute(sql.SQL("update public.print_jobs set {}=NULL where id=%s").format(sql.Identifier(column)), (job_id,))
        with psycopg.connect(DSN) as db:
            rows=db.execute("select state from public.print_jobs where order_id=%s", (order_id,)).fetchall()
            assert rows == [("FAILED",)], rows
    print("ORDER_RESEND_POSTGRES_SERVICE_READ_ONLY_SAFETY_OK")

order_resend_postgres_test()

# Integrated #89 check uses the same authoritative REVIEW guard.
with patch.dict(os.environ, {"PRINT_ARTWORK_TOKEN_SECRET": "test" * 16,
                           "PRINT_PUBLIC_BASE_URL": "https://isolated.invalid"}):
    module.commerce = SimpleNamespace(store=SimpleNamespace(order=lambda oid: {
        "id": oid, "status": "待處理", "print_path": "fixture.png"}))
    service.client = SimpleNamespace(ready=True, get_all_tasks=lambda: {"data": []})
    try:
        service.check_order_resend(review_id)
        raise AssertionError("resend-check bypassed historical review")
    except PrintError as exc:
        assert exc.code == "HANDOFF_REVIEW_REQUIRED", exc.code
print("INTEGRATED_88_89_POSTGRES_RESEND_REVIEW_BLOCKED_OK")

# Auto dispatch is opt-in independently of manual vendor readiness. Use the
# production service over PostgreSQL; a pause must not consume durable rows.
from print_vendor import YunPrintClient
pause_order = 'auto-switch-postgres-pending'
with psycopg.connect(DSN) as db:
    db.execute("delete from public.print_handoffs where order_id=%s", (pause_order,))
    db.execute("""insert into public.orders
        (id,customer_name,payment_method,model_id,model_name,style_id,style_name,
         unit_price,quantity,total,status,created_at_unix)
        values (%s,'fixture','cash','m','m','s','s',100,1,100,'待處理',1)
        on conflict (id) do nothing""", (pause_order,))
    db.execute("""insert into public.print_handoffs
        (order_id,request_key,marker_version,state)
        values (%s,'auto-switch-pg-marker','auto-print-handoff-v1','PENDING')""", (pause_order,))
with patch.dict(os.environ, {'PRINT_ARTWORK_TOKEN_SECRET': 'test'*16,
                            'PRINT_PUBLIC_BASE_URL': 'https://isolated.invalid'}):
    for master, auto in (('true', None), ('true', 'false'), ('false', 'true')):
        calls = []
        env = {'YUN_PRINT_ENABLED': master, 'YUN_PRINT_DEVICE_ID': 'fixture',
               'YUN_PRINT_DEVICE_KEY': 'fixture-only', 'CI': 'true'}
        if auto is not None:
            env['YUN_AUTO_PRINT_ENABLED'] = auto
        client = YunPrintClient(env=env, transport=lambda *args: calls.append(args))
        paused = PrintService(module, client=client)
        assert paused.vendor_ready == (master == 'true')
        for _ in range(3):
            assert paused.dispatch_auto_once() == []
            assert paused.recover_auto_handoffs_once() == []
        with psycopg.connect(DSN) as db:
            row = db.execute('select state,attempt_count,lease_token from public.print_handoffs where order_id=%s',
                             (pause_order,)).fetchone()
        assert row == ('PENDING', 0, None), row
        assert calls == []
print('PRINT_AUTO_SWITCH_POSTGRES_PAUSE_WITH_MANUAL_READY_OK')


# Real PostgreSQL concurrency: identical operation keys create one attempt;
# distinct operator actions coexist even while an old task is SENDING.
def independent_authorize(key):
    with psycopg.connect(DSN) as db:
        return db.execute("""select public.authorize_manual_reprint(
            %s,%s,%s,'fixture-clerk','列印中','{}'::jsonb,false)""",
            (manual_order,key,'f'*64)).fetchone()[0]
with ThreadPoolExecutor(max_workers=6) as pool:
    same=list(pool.map(independent_authorize,['independent-pg-same-0001']*6))
assert all(x['ok'] for x in same),same
assert len({x['job']['id'] for x in same})==1
with ThreadPoolExecutor(max_workers=6) as pool:
    different=list(pool.map(independent_authorize,[f'independent-pg-key-{i:04}' for i in range(6)]))
assert all(x['ok'] for x in different),different
assert len({x['job']['attempt_no'] for x in different})==6
# Claims no longer depend on being the highest attempt; each authorized action
# can send once. Old callbacks do not quarantine these separate actions.
for item in [same[0],*different]:
    with psycopg.connect(DSN) as db:
        result=db.execute("select public.claim_manual_reprint_send_if_safe(%s,'nonce',now()+interval '1 day','fixture')",
                          (item['job']['id'],)).fetchone()[0]
        assert result['ok'],result
with psycopg.connect(DSN) as db:
    db.execute("select public.apply_print_callback_safely(%s,'2','old completed')",(manual_old,))
    rows=db.execute('select state,ambiguous_operation from public.print_jobs where id=any(%s::uuid[])',
                    ([x['job']['id'] for x in [same[0],*different]],)).fetchall()
assert all(row==('SENDING',None) for row in rows),rows
print('INDEPENDENT_MANUAL_POSTGRES_CONCURRENCY_AND_CALLBACK_OK')

# Incomplete snapshots must fail before allocating an attempt/audit/request.
with psycopg.connect(DSN) as db:
    latest_id = db.execute('select id from public.print_jobs where order_id=%s order by attempt_no desc limit 1',
                           (manual_order,)).fetchone()[0]
    db.execute('update public.print_jobs set profile_complete=false where id=%s', (latest_id,))
    before = db.execute('select count(*) from public.print_jobs where order_id=%s', (manual_order,)).fetchone()[0]
    result = db.execute("""select public.authorize_manual_reprint(
        %s,'invalid-manual-snapshot-0001',%s,'fixture-clerk','列印中','{}'::jsonb,false)""",
        (manual_order, 'f'*64)).fetchone()[0]
    assert result == {'ok': False, 'code': 'PROFILE_MISSING'}, result
    assert db.execute('select count(*) from public.print_jobs where order_id=%s', (manual_order,)).fetchone()[0] == before
    assert not db.execute("select 1 from public.print_requests where request_key='invalid-manual-snapshot-0001'").fetchone()
    db.rollback()
print('INDEPENDENT_MANUAL_POSTGRES_INVALID_SNAPSHOT_NO_ATTEMPT_OK')

# Automatic send cannot bypass an independent queued/unknown/manual task.
with psycopg.connect(DSN) as db:
    guarded_order='guarded-auto-'+uuid.uuid4().hex
    ordinary_id,manual_id=str(uuid.uuid4()),str(uuid.uuid4())
    db.execute("""insert into public.print_jobs(id,order_id,attempt_no,artwork_path,artwork_token_nonce,state,manual_independent)
        values (%s,%s,1,'fixture.png','auto','PREPARED',false),(%s,%s,2,'fixture.png','manual','QUEUED',true)""",
        (ordinary_id,guarded_order,manual_id,guarded_order))
    for state in ('PREPARED','QUEUED','SENDING','UNKNOWN','COMPLETED'):
        db.execute('update public.print_jobs set state=%s where id=%s',(state,manual_id))
        result=db.execute("select public.claim_print_send_if_safe(%s,'test',now()+interval '1 day','fixture')",(ordinary_id,)).fetchone()[0]
        assert not result['ok'],(state,result)
        assert db.execute('select state from public.print_jobs where id=%s',(ordinary_id,)).fetchone()[0]=='PREPARED'
print('AUTO_SEND_INDEPENDENT_MANUAL_QUEUED_UNKNOWN_COMPLETED_BLOCKED_OK')

# Generic manual retry must not discard a revision's identity or bypass its gate.
revision_clone_order='revision-clone-guard-'+uuid.uuid4().hex
revision_clone_id=str(uuid.uuid4())
with psycopg.connect(DSN) as db:
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,artwork_path,artwork_sha256,artwork_token_nonce,state,
         manual_independent,profile_complete,sku_id,width_mm,height_mm,left_mm,top_mm,copies,spot_color,channel,angle)
        values (%s,%s,1,'revision-fixture.png',%s,'fixture','PREPARED',true,true,'fixture',80,160,1,2,1,'','1',0)""",
        (revision_clone_id,revision_clone_order,'a'*64))
    db.execute("""insert into public.print_events(id,job_id,event_key,event_type,payload_json)
        values (%s,%s,%s,'MANUAL_REPRINT_AUTHORIZED',jsonb_build_object('version',2,'versionHash',%s::text))""",
        (str(uuid.uuid4()),revision_clone_id,'revision-clone-'+uuid.uuid4().hex,'b'*64))
    for index in range(2):
        key='revision-clone-blocked-'+uuid.uuid4().hex
        result=db.execute("""select public.authorize_manual_reprint(
            %s,%s,%s,'fixture-clerk','待處理','{}'::jsonb,false)""",
            (revision_clone_order,key,'c'*64)).fetchone()[0]
        assert result=={'ok':False,'code':'REVISION_REVIEW_REQUIRED'},result
        assert db.execute('select count(*) from public.print_jobs where order_id=%s',(revision_clone_order,)).fetchone()[0]==1
        assert not db.execute('select 1 from public.print_requests where request_key=%s',(key,)).fetchone()
    assert db.execute('select state from public.print_jobs where id=%s',(revision_clone_id,)).fetchone()[0]=='PREPARED'
revision_store=PrintStore(SimpleNamespace(USE_SUPABASE=True,SUPABASE=_PostgresSupabaseAdapter()))
assert revision_store.revision_authorization(revision_clone_id)=={'version':2,'versionHash':'b'*64}
print('REVISION_GENERIC_MANUAL_CLONE_POSTGRES_BLOCKED_NO_JOB_OR_REQUEST_OK')
