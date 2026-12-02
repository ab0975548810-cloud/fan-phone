"""Run only against the disposable CI PostgreSQL database."""
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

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
              outputPath='fixture-v2.png', proof={'alphaExpansion':False})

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


def create(_):
    with psycopg.connect(DSN) as db:
        db.execute('set local role service_role')
        return db.execute('select public.create_remanufacture_order(%s,2,%s,%s,%s,%s,%s)',
                          (parent,revision_hash,child,'qa',Jsonb(design),revision_hash)).fetchone()[0]


with ThreadPoolExecutor(2) as workers:
    first, second = workers.map(create, range(2))
assert first['id'] == second['id'] and first['order_id'] == child
assert first['artwork_sha256'] == artwork_hash and first['manual_independent']
with psycopg.connect(DSN) as db:
    assert db.execute('select remake_source_id,total,unit_price from public.orders where id=%s',(child,)).fetchone() == (parent,0,0)
    assert db.execute('select count(*) from public.print_jobs where order_id=%s',(child,)).fetchone() == (1,)
    assert db.execute('select count(*) from public.print_handoffs where order_id=%s',(child,)).fetchone() == (0,)
    assert db.execute('select total,status from public.orders where id=%s',(parent,)).fetchone() == (200,'已完成')
    db.execute('set local role service_role')
    claimed = db.execute("""select public.claim_manual_reprint_send_if_safe(
        %s,'new-nonce',now()+interval '1 hour','fixture')""",(first['id'],)).fetchone()[0]
    assert claimed['ok'] and claimed['job']['state'] == 'SENDING'
print('POSTGRES_REMANUFACTURE_ATOMIC_AND_IDEMPOTENT_OK')
