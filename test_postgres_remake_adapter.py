"""Run only against the disposable CI PostgreSQL database."""
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from urllib.parse import urlsplit

_test_dsn = urlsplit(os.environ.get("TEST_POSTGRES_DSN",""))
_app_dsn = urlsplit(os.environ.get("DATABASE_URL",""))
assert _test_dsn.hostname in ("localhost","127.0.0.1","::1"), "A disposable local test database is required"
assert (_app_dsn.hostname, _app_dsn.port, _app_dsn.path) == (_test_dsn.hostname, _test_dsn.port, _test_dsn.path), "The app must target the same disposable database"

import psycopg
from psycopg.types.json import Jsonb


DSN = os.environ['TEST_POSTGRES_DSN']
parent = 'REMAKE-PG-' + uuid4().hex
child = 'MK-' + uuid4().hex
source = uuid4()
base_hash, artwork_hash, revision_hash = 'b'*64, 'a'*64, 'c'*64
profile = dict(sourceJobId=str(source), sku_id='fixture', width_mm=71.63, height_mm=149.61,
               left_mm=12, top_mm=13, angle=90, copies=1, channel='1', spot_color='')
design = dict(mode='pixel-v1', profile=profile, baseSha=base_hash, outputSha=artwork_hash,
              outputPath='fixture-v2.png', mockupPath='fixture-new-thumbnail.png', proof={'alphaExpansion':False})

with psycopg.connect(DSN) as db:
    db.execute("""insert into public.orders
        (id,customer_name,payment_method,model_id,model_name,style_id,style_name,unit_price,quantity,
         total,status,print_path,created_at_unix) values (%s,'QA','cash','m','phone','s','case',
         200,1,200,'已完成','fixture-v1.png',0)""", (parent,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,sku_id,artwork_path,artwork_sha256,artwork_token_nonce,profile_complete,
         width_mm,height_mm,left_mm,top_mm,angle,copies,channel,spot_color,state)
        values (%s,%s,1,'fixture','fixture-v1.png',%s,'nonce',true,71.63,149.61,12,13,90,1,'1','','COMPLETED')""",
        (source,parent,base_hash))
    db.execute("""insert into public.order_design_versions
        (order_id,version,document,actor,request_id,content_hash) values (%s,2,%s,'qa','revision',%s)""",
        (parent,Jsonb(design),revision_hash))


from postgres_data import PostgresData
adapter = PostgresData(os.environ['DATABASE_URL'])
def create(_):
    return adapter.rpc('create_remanufacture_order',{
        'p_parent':parent,'p_version':2,'p_hash':revision_hash,'p_child':child,
        'p_actor':'qa','p_document':design,'p_child_hash':revision_hash
    }).execute().data


with ThreadPoolExecutor(2) as workers:
    first, second = workers.map(create, range(2))
assert first['id'] == second['id'] and first['order_id'] == child
assert first['artwork_sha256'] == artwork_hash and first['manual_independent']
with psycopg.connect(DSN) as db:
    assert db.execute('select remake_source_id,total,unit_price,print_path,mockup_path from public.orders where id=%s',(child,)).fetchone() == (parent,0,0,'fixture-v2.png','fixture-new-thumbnail.png')
    assert db.execute('select count(*) from public.print_jobs where order_id=%s',(child,)).fetchone() == (1,)
    assert db.execute('select count(*) from public.print_handoffs where order_id=%s',(child,)).fetchone() == (0,)
    assert db.execute('select total,status from public.orders where id=%s',(parent,)).fetchone() == (200,'已完成')
    claimed = adapter.rpc('claim_manual_reprint_send_if_safe',{
        'p_job_id':first['id'],'p_artwork_token_nonce':'new-nonce',
        'p_artwork_token_expires_at':'2099-01-01T00:00:00Z','p_device_id':'fixture'
    }).execute().data
    assert claimed['ok'] and claimed['job']['state'] == 'SENDING'
print('POSTGRES_REMANUFACTURE_ATOMIC_AND_IDEMPOTENT_OK')

adapter.pool.close()

# The actual back-office routes must keep reading version metadata after cutover.
# Original rows and MK revisions use the same read path. No vendor is contacted.
import requests

def forbid_network(*args, **kwargs):
    raise AssertionError('unexpected vendor or storage request in isolated summary test')

requests.Session.request = forbid_network
os.environ.update(FLASK_SECRET_KEY='synthetic-print-summary-key',
                  FILE_STORAGE_BACKEND='r2', R2_ROLLBACK_MIRROR='false',
                  YUN_PRINT_ENABLED='false', YUN_AUTO_PRINT_ENABLED='false')
import app
import commerce_patch
import print_center

assert app.POSTGRES_MODE
commerce_patch.install(app)
print_center.install(app)
with psycopg.connect(DSN) as db:
    db.execute("""
        INSERT INTO public.order_design_versions
            (order_id, version, document, actor, request_id, content_hash)
        VALUES (%s, 3, %s, 'qa', 'layered-summary', %s)
        """, (parent, Jsonb({'revisionPrint': {'mode': 'layered-v1', 'outputSha': 'd'*64},
                             'objects': [{'text': 'must not be returned'}]}), 'e'*64))

client = app.app.test_client()
summary_path = '/api/admin/print/order-summaries'
query = {'order_ids': ','.join((parent, child))}
assert client.get(summary_path, query_string=query).status_code == 401
with client.session_transaction() as session:
    session['logged_in'] = True
response = client.get(summary_path, query_string=query)
assert response.status_code == 200, response.get_json()
summaries = response.get_json()['jobs']
assert set(summaries) == {parent, child}
assert summaries[parent]['job']['id'] == str(source)
assert summaries[parent]['job']['state'] == 'COMPLETED'
assert summaries[parent]['latest_production']['version'] == 3
assert summaries[parent]['latest_production']['production_url'].endswith('/3/outputPath')
assert summaries[child]['job']['id'] == first['id']
assert summaries[child]['job']['state'] == 'SENDING'
assert 'must not be returned' not in response.get_data(as_text=True)

history = client.get('/api/admin/print/order-history/' + parent)
assert history.status_code == 200, history.get_json()
assert [v['version'] for v in history.get_json()['versions']] == [3, 2]
assert all(v['production_url'].endswith(f"/{v['version']}/outputPath")
           for v in history.get_json()['versions'])
assert history.get_json()['attempts'][0]['id'] == str(source)
assert 'must not be returned' not in history.get_data(as_text=True)
with psycopg.connect(DSN) as db:
    assert db.execute('select count(*) from public.print_jobs where order_id=%s', (child,)).fetchone() == (1,)
print('POSTGRES_ADMIN_PRINT_SUMMARIES_AND_HISTORY_OK')
app.SUPABASE.pool.close()


# Real PostgreSQL persistence for upload-based manual attempts; no live vendor.
from unittest.mock import patch
from types import SimpleNamespace
from uploaded_reprint import prepare_job, sha

upload_parent = 'UPLOAD-PG-' + uuid4().hex
upload_source = uuid4()
upload_bytes, original_bytes = b'isolated verified new PNG', b'isolated original PNG'
with psycopg.connect(DSN) as db:
    db.execute("""insert into public.orders
        (id,customer_name,payment_method,model_id,model_name,style_id,style_name,unit_price,quantity,
         total,status,print_path,created_at_unix) values (%s,'QA','cash','m','phone','s','film',
         490,1,490,'已完成','upload-fixture-v1.png',0)""", (upload_parent,))
    db.execute("""insert into public.print_jobs
        (id,order_id,attempt_no,sku_id,artwork_path,artwork_sha256,artwork_token_nonce,profile_complete,
         width_mm,height_mm,left_mm,top_mm,angle,copies,channel,spot_color,state)
        values (%s,%s,1,'fixture','upload-fixture-v1.png',%s,'nonce',true,61.5,37.5,71,30,0,1,'1','','COMPLETED')""",
        (upload_source,upload_parent,sha(original_bytes)))

upload_order = dict(id=upload_parent,print_path="upload-fixture-v1.png")
upload_original = dict(id=str(upload_source), sku_id="fixture",artwork_sha256=sha(original_bytes),
                       width_mm=61.5,height_mm=37.5,left_mm=71,top_mm=30,angle=0)
upload_profile = dict(width_mm=62.1,height_mm=38.1,left_mm=70.7,top_mm=29.7,angle=0)
upload_adapter = PostgresData(DSN)
upload_ctx = SimpleNamespace(SUPABASE=upload_adapter)

def stage(pixels_hash):
    return prepare_job(upload_ctx,upload_order,upload_original,upload_profile,upload_bytes,
                       {"pixelHash":pixels_hash},"qa")

with patch("order_designs.persist_asset",return_value="upload-fixture-v2.png") as save_png:
    with ThreadPoolExecutor(2) as executor:
        ua,ub = executor.map(stage, [sha(upload_bytes)]*2)
    assert ua == ub and save_png.call_count == 1
    try:
        stage("different transparent artwork")
        raise AssertionError("must block second distinct upload while first is active")
    except ValueError:
        pass
    assert save_png.call_count == 1

with psycopg.connect(DSN) as db:
    assert db.execute("SELECT total,status,print_path FROM public.orders WHERE id=%s",(upload_parent,)).fetchone() == (
        490,"已完成","upload-fixture-v1.png")
    assert db.execute("SELECT count(*) FROM public.orders WHERE remake_source_id=%s",(upload_parent,)).fetchone()==(0,)
    assert db.execute("""SELECT attempt_no,artwork_path,width_mm::float8,height_mm::float8,copies,manual_independent,state
                         FROM public.print_jobs WHERE order_id=%s ORDER BY attempt_no""",(upload_parent,)).fetchall()==[
        (1,"upload-fixture-v1.png",61.5,37.5,1,False,"COMPLETED"),
        (2,"upload-fixture-v2.png",62.1,38.1,1,True,"PREPARED")]
    claim = upload_adapter.rpc("claim_manual_reprint_send_if_safe",{
        "p_job_id":ua[0]["id"], "p_artwork_token_nonce":"upload-claim",
        "p_artwork_token_expires_at":"2099-01-01T00:00:00Z","p_device_id":"fixture"}).execute().data
    assert claim["ok"] and claim["job"]["state"]=="SENDING" and not claim["job"]["vendor_taskid"]

upload_adapter.pool.close()
print("POSTGRES_UPLOADED_REPRINT_ATOMIC_AND_IDEMPOTENT_OK")
