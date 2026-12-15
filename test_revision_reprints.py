"""Full-layer V2 uses immutable historical artwork and fake vendor dispatch only."""
import copy
import io
import os
import unittest
from unittest import mock
from PIL import Image
import test_order_designs as fixtures
from pixel_order_designs import sha

app=fixtures.app
HEAD={'X-Order-Design':'1'}


class RevisionReprintTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.OrderDesignTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)
        self.fx.draft['objects'][1]['styles']=[]  # Fabric toObject() representation.
        self.client=self.fx.client

    def test_remake_r2_copies_are_bounded_and_reuse_exact_bytes(self):
        import threading
        import time
        from types import SimpleNamespace
        from remanufacture_orders import _copy_layer_assets
        sources={f'private/file-{i}.png': bytes([i])*40 for i in range(1,8)}
        keys=list(sources)
        document={'objects':[{'type':'image','src':p} for p in keys[2:]],
                  'production':{'maskPath':keys[0]}, 'editorContext':{'previewPath':keys[1]}}
        original=copy.deepcopy(document)
        fake=SimpleNamespace(USE_SUPABASE=True)
        lock=threading.Lock()
        gate=threading.Barrier(3)
        active=maximum=reads=0
        writes={}
        def read(_app,path):
            nonlocal active,maximum,reads
            with lock:
                active+=1;maximum=max(maximum,active);reads+=1;first=reads<=3
            if first:gate.wait(timeout=5)
            time.sleep(.01)
            with lock:active-=1
            return sources[path]
        def persist(_app,child,raw):
            key=f'{child}/{sha(raw)}.png'
            with lock:writes[key]=raw
            return key
        with mock.patch('order_designs.uses_r2',return_value=True), \
                mock.patch('order_designs.r2_client') as init, \
                mock.patch('remanufacture_orders.read',side_effect=read), \
                mock.patch('remanufacture_orders.persist_asset',side_effect=persist):
            result=_copy_layer_assets(fake,'child',document)
        self.assertEqual((maximum,reads),(3,len(sources)))
        init.assert_called_once_with()
        self.assertEqual(document,original)
        self.assertEqual(writes[result['production']['maskPath']],sources[keys[0]])
        self.assertEqual(writes[result['editorContext']['previewPath']],sources[keys[1]])
        self.assertEqual([writes[o['src']] for o in result['objects']],[sources[k] for k in keys[2:]])

    def prepare(self, product='phone_case'):
        shop=app.cloud_get_json('shop_data',app.DATA_FILE,app.DEFAULT_SHOP_DATA)
        model=shop['models'][0];model['product_type']=product;model['direct_style_id']=self.fx.style;shop['styles'][0]['product_type']=product
        if product=='camera_film':
            shop['styles'][0].update(colors=[],model_colors={},price=1)
            model['case_profiles'][self.fx.style].update(print_w=41.1,print_h=21.7)
            self.fx.draft['production'].update(printW=41.1,printH=21.7)
        app.local_save_json(app.DATA_FILE,shop)
        import security_perf
        security_perf._CACHE.clear()
        order=self.fx.create_original()
        job=app.print_center.prepare(order,'revision-original-'+order)
        job=app.print_center.store.patch_job(job['id'],{'state':'COMPLETED'})
        return order,job

    def revised(self, order):
        work=self.fx.open(order);candidate=self.fx.candidate(work)
        candidate['objects'][0]['left']+=5
        result=self.fx.save(order,work,candidate)
        self.assertEqual(result.status_code,200,result.json)
        return result.json

    def payload(self, saved):
        return {'version':saved['version'],'hash':saved['hash'],'confirm':'compared-v1-v2','reason':'僅移動一張貼紙','costCents':1250}

    def test_real_720_two_products_private_compare_immutable_v1_and_fake_dispatch(self):
        for product in ('phone_case','camera_film'):
            with self.subTest(product=product):
                order,source=self.prepare(product);original=copy.deepcopy(app.commerce.store.order(order));finance=copy.deepcopy(app.commerce.read())
                saved=self.revised(order);rows=app.order_designs.rows(order);proof=rows[-1]['document']['revisionPrint']
                self.assertTrue(proof.get('profile'),proof)
                self.assertEqual(proof['baseSha'],source['artwork_sha256'])
                self.assertNotEqual(proof['outputSha'],proof['baseSha'])
                self.assertEqual(rows[0]['document']['objects'][1],rows[-1]['document']['objects'][1])
                root=f'/api/admin/order-design/{order}/revision';payload=self.payload(saved)
                reviewed=self.client.post(root+'/review',headers=HEAD,json=payload)
                self.assertEqual(reviewed.status_code,200,reviewed.json)
                self.assertFalse(reviewed.json['enabled'])
                for key in ('basePath','outputPath'):
                    url=reviewed.json['design'][key]
                    self.assertEqual(app.app.test_client().get(url).status_code,401)
                    raw=self.client.get(url).data;im=Image.open(io.BytesIO(raw))
                    self.assertEqual(im.size,tuple(proof['size']));self.assertAlmostEqual(im.info['dpi'][0],720,delta=.1)
                    self.assertEqual(sha(raw),proof['baseSha' if key=='basePath' else 'outputSha'])
                self.assertEqual(self.client.post(root+'/confirm',headers=HEAD,json=payload).status_code,422)
                with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
                    result=self.client.post(root+'/confirm',headers=HEAD,json=payload);self.assertEqual(result.status_code,200,result.json)
                    again=self.client.post(root+'/confirm',headers=HEAD,json=payload);self.assertEqual(again.json['jobId'],result.json['jobId'])
                    self.fx.fixture.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'revision-'+order,'status':0}}
                    calls=len(self.fx.fixture.fake.calls)
                    for _ in range(2):
                        sent=self.client.post(root+'/send',headers=HEAD,json=payload);self.assertEqual(sent.status_code,200,sent.json)
                    self.assertEqual(len(self.fx.fixture.fake.calls),calls+1)
                self.assertEqual(app.print_center.store.job(source['id']),source)
                self.assertEqual(app.commerce.store.order(order),original);self.assertEqual(app.commerce.read(),finance)
                reopened=self.fx.open(order);self.assertEqual(reopened['version'],2);self.assertEqual(reopened['hash'],saved['hash'])

    def test_no_historical_profile_preserves_draft_but_rejects_forged_proof(self):
        order=self.fx.create_original();work=self.fx.open(order);candidate=self.fx.candidate(work)
        candidate['revisionPrint']={'mode':'layered-v1','profile':{'sourceJobId':'forged'},'outputPath':'other-order.png'}
        result=self.fx.save(order,work,candidate);self.assertEqual(result.status_code,200,result.json)
        proof=app.order_designs.rows(order)[-1]['document']['revisionPrint'];self.assertIsNone(proof['profile'])
        self.assertNotIn('outputPath',proof)
        root=f'/api/admin/order-design/{order}/revision'
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            self.assertEqual(self.client.post(root+'/review',headers=HEAD,json=self.payload(result.json)).status_code,422)
            self.assertEqual(self.client.post(root+'/confirm',headers=HEAD,json=self.payload(result.json)).status_code,422)
            self.assertEqual(self.client.post(root+'/finish',headers=HEAD,json=self.payload(result.json)).status_code,422)
        self.assertEqual(self.fx.fixture.fake.calls,[])

    def test_layered_remake_can_be_edited_and_remade_again(self):
        order,_=self.prepare('camera_film')
        finance=copy.deepcopy(app.commerce.read())
        receive='/api/Device/receiveTask'
        child=order
        with mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true','ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            for response_id in ('layered-child','layered-grandchild'):
                saved=self.revised(child)
                fake=self.fx.fixture.fake
                fake.responses[receive]={'code':0,'data':{'taskid':response_id,'status':0}}
                response=self.client.post(f'/api/admin/order-design/{child}/revision/finish',headers=HEAD,
                    json={key:saved[key] for key in ('version','hash')})
                self.assertEqual(response.status_code,200,response.json)
                new_id=response.json['orderId']
                opened=self.fx.open(new_id)
                self.assertEqual((opened['version'],len(opened['design']['objects'])),(1,2))
                order_row=app.commerce.store.order(new_id)
                self.assertEqual(order_row['remake_source_id'],child)
                self.assertNotEqual(order_row['mockup_path'],order_row['print_path'])
                with Image.open(io.BytesIO(self.client.get(f'/api/admin/order_file/{new_id}/preview').data)) as thumb:
                    self.assertLessEqual(max(thumb.size),1200)
                child=new_id
        self.assertEqual(app.commerce.read(),finance)
        self.assertEqual([path for path,_ in self.fx.fixture.fake.calls],[receive,receive])

    def test_r2_remake_preview_reads_saved_child_image_not_legacy_key(self):
        child = 'MK-fixture-child'
        url = f'/api/admin/order_file/{child}/preview'
        row = {'remake_source_id': 'parent', 'print_path': 'revisions/print.png',
               'mockup_path': 'revisions/updated-preview.png'}
        revised_preview = fixtures.fx.image()
        with mock.patch.object(app, 'USE_SUPABASE', True), \
                mock.patch.object(app.commerce.store, 'order', return_value=row) as order_lookup, \
                mock.patch.object(app, '_supabase_signed_url', return_value='https://fixture.invalid/legacy.png') as legacy, \
                mock.patch('design_sources.read', return_value=revised_preview) as read:
            response = app.app.test_client().get(url)
            self.assertEqual(response.status_code, 401)
            order_lookup.assert_not_called()
            read.assert_not_called()
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, revised_preview)
            self.assertEqual(response.mimetype, 'image/png')
            self.assertIn('private', response.headers['Cache-Control'])
            self.assertIn('no-store', response.headers['Cache-Control'])
            order_lookup.assert_called_once_with(child)
            read.assert_called_once_with(app, row['mockup_path'])
            legacy.assert_not_called()
            ordinary = self.client.get('/api/admin/order_file/fan-ordinary-preview-fixture/preview')
            self.assertEqual(ordinary.status_code, 302)
            legacy.assert_called_once_with('orders/fan-ordinary-preview-fixture/preview.png', 300)

    def test_finish_retries_definitive_failure_on_the_same_job(self):
        order,source=self.prepare()
        saved=self.revised(order)
        payload={key:saved[key] for key in ('version','hash')}
        route=f'/api/admin/order-design/{order}/revision/finish'
        self.assertEqual(app.app.test_client().post(route,headers=HEAD,json=payload).status_code,401)
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'false'}):
            self.assertEqual(self.client.post(route,headers=HEAD,json=payload).status_code,422)
        fake=self.fx.fixture.fake
        receive='/api/Device/receiveTask'
        finance=copy.deepcopy(app.commerce.read())
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            self.assertEqual(self.client.post(route,json=payload).status_code,403)
            fake.responses[receive]={'code':3,'msg':'fixture rejected'}
            failed=self.client.post(route,headers=HEAD,json=payload)
            self.assertEqual(failed.json['code'],'VENDOR_REJECTED',failed.json)
            prepared=app.print_center.store.jobs_for_order(order)
            self.assertEqual(len(prepared),2)
            fake.responses[receive]={'code':0,'data':{'taskid':'fixture-safe-retry','status':0}}
            result=self.client.post(route,headers=HEAD,json=payload)
            self.assertEqual(result.status_code,200,result.json)
            self.assertEqual(result.json['vendorTaskId'],'fixture-safe-retry')
            self.assertEqual(self.client.post(route,headers=HEAD,json=payload).json,result.json)
        self.assertEqual([path for path,_ in fake.calls],[receive,receive])
        self.assertEqual(fake.calls[0][1]['order_id'],fake.calls[1][1]['order_id'])
        self.assertEqual(len(app.print_center.store.jobs_for_order(order)),2)
        self.assertEqual(len(app.order_designs.rows(order)),2)
        self.assertEqual(app.print_center.store.job(source['id']),source)
        self.assertEqual(app.commerce.read(),finance)

    def test_finish_queries_unknown_result_without_resending(self):
        order,_=self.prepare('camera_film')
        saved=self.revised(order)
        payload={key:saved[key] for key in ('version','hash')}
        route=f'/api/admin/order-design/{order}/revision/finish'
        fake=self.fx.fixture.fake
        receive='/api/Device/receiveTask'
        lookup='/api/Device/getAllTasks'
        fake.timeout_paths.add(receive)
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            first=self.client.post(route,headers=HEAD,json=payload)
            self.assertEqual(first.json['code'],'RECONCILE_REQUIRED',first.json)
            summary=self.client.get('/api/admin/print/order-summaries',query_string={'order_ids':order}).json['jobs'][order]
            self.assertEqual((summary['job']['version'],summary['job']['state']),(2,'UNKNOWN'))
            self.assertIsNone(summary['last_sent'])
            self.assertIsNone(self.client.get('/api/admin/print/recent-revision-order').json['order_id'])
            attempt=fake.calls[0][1]['order_id']
            fake.responses[lookup]={'code':0,'data':{'list':[]}}
            missing=self.client.post(route,headers=HEAD,json=payload)
            self.assertEqual(missing.json['code'],'RECONCILE_REQUIRED',missing.json)
            fake.responses[lookup]={'code':0,'data':{'list':[{'order_id':attempt,'taskid':'fixture-found','status':0}]}}
            recovered=self.client.post(route,headers=HEAD,json=payload)
            self.assertEqual(recovered.json['vendorTaskId'],'fixture-found',recovered.json)
            self.assertEqual(self.client.post(route,headers=HEAD,json=payload).json,recovered.json)
        self.assertEqual([path for path,_ in fake.calls],[receive,lookup,lookup])
        summary=self.client.get('/api/admin/print/order-summaries',query_string={'order_ids':order}).json['jobs'][order]
        self.assertEqual(summary['last_sent']['vendor_taskid'],'fixture-found')
        self.assertIsNone(summary['last_sent']['sent_at'])
        self.assertTrue(summary['last_sent']['last_reconciled_at'])
        self.assertEqual(self.client.get('/api/admin/print/recent-revision-order').json['order_id'],order)
        self.assertEqual([path for path,_ in fake.calls],[receive,lookup,lookup])

    def test_history_matches_exact_version_when_v2_and_v3_have_identical_bytes(self):
        order,source=self.prepare()
        saved=self.revised(order)
        v2=app.order_designs.rows(order)[-1]
        v3=app.order_designs.append(order,2,v2['document'],'test','identical-content-fixture')
        self.assertEqual(v3,{'ok':True,'version':3})
        fake=self.fx.fixture.fake
        receive='/api/Device/receiveTask'
        fake.responses[receive]={'code':0,'data':{'taskid':'only-v3-task','status':0}}
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            result=self.client.post(f'/api/admin/order-design/{order}/revision/finish',
                                    headers=HEAD,json={'version':3,'hash':saved['hash']})
        self.assertEqual(result.status_code,200,result.json)
        app.order_designs.append(order,3,{**v2['document'],'revisionPrint':{'mode':'layered-v1','profile':None}},
                                 'test','draft-without-production-fixture')
        summary=self.client.get('/api/admin/print/order-summaries',query_string={'order_ids':order}).json['jobs'][order]
        self.assertEqual(summary['latest_revision']['version'],4)
        self.assertNotIn('production_url',summary['latest_revision'])
        self.assertEqual(summary['latest_production']['version'],3)
        self.assertEqual((summary['job']['version'],summary['last_sent']['vendor_taskid']),(3,'only-v3-task'))
        route=f'/api/admin/print/order-history/{order}'
        anonymous=app.app.test_client()
        self.assertEqual(anonymous.get(route).status_code,401)
        self.assertEqual(anonymous.get('/api/admin/print/recent-revision-order').status_code,401)
        self.assertEqual(anonymous.get(summary['latest_production']['production_url']).status_code,401)
        history=self.client.get(route)
        self.assertIn('no-store',history.headers['Cache-Control'])
        self.assertEqual([v['version'] for v in history.json['versions']],[4,3,2,1])
        self.assertEqual([(j['version'],j['vendor_taskid']) for j in history.json['attempts']],
                         [(3,'only-v3-task'),(None,source['vendor_taskid'])])
        self.assertNotIn('document',history.json['versions'][1])
        self.assertNotIn('artwork_path',history.json['attempts'][0])
        self.assertEqual([path for path,_ in fake.calls],[receive])

    def test_multilayer_archived_revision_reseals_only_validated_frozen_policy(self):
        import test_multilayer_templates as templates
        layered=templates.MultilayerTests();layered.setUp();self.addCleanup(layered.doCleanups)
        design=layered.design();design['orderDesignVersion']=1
        design['objects'][1]['styles']=[]
        order=layered.create(design).json['order_id']
        source=app.print_center.prepare(order,'revision-multilayer-original-'+order)
        source=app.print_center.store.patch_job(source['id'],{'state':'COMPLETED'})
        original=copy.deepcopy(app.commerce.store.order(order));finance=copy.deepcopy(app.commerce.read())
        work=self.fx.open(order,layered.client)
        v1=copy.deepcopy(app.order_designs.rows(order)[0])
        self.assertEqual(v1['document']['layer_contract_version'],'multilayer-v1')
        self.assertEqual(len(v1['document']['objects']),30)
        candidate=self.fx.candidate(work,layered.client)
        forged=copy.deepcopy(candidate);forged['objects'][0]['locked']=False;forged['objects'][0]['canMove']=True
        denied=self.fx.save(order,work,forged,layered.client)
        self.assertEqual(denied.status_code,422,denied.json)
        self.assertEqual(app.order_designs.rows(order),[v1])
        # Remove today's template entirely: archived V1 permissions and assets
        # must remain sufficient to render and verify an allowed sticker move.
        app.local_save_json(app.TEMPLATES_FILE,{'templates':[],'categories':[]})
        moved=27
        self.assertEqual(candidate['objects'][moved]['type'],'image')
        self.assertTrue(candidate['objects'][moved]['canMove'])
        candidate['objects'][moved]['left']+=40
        candidate['objects'][moved]['normalizedGeometry']['x']+=.2
        saved=self.fx.save(order,work,candidate,layered.client)
        self.assertEqual(saved.status_code,200,saved.json)
        rows=app.order_designs.rows(order);self.assertEqual(rows[0],v1)
        proof=rows[-1]['document']['revisionPrint']
        self.assertTrue(proof.get('profile'),proof)
        self.assertEqual(proof['baseSha'],source['artwork_sha256'])
        self.assertNotEqual(proof['outputSha'],proof['baseSha'])
        for index,(before,after) in enumerate(zip(v1['document']['objects'],rows[-1]['document']['objects'])):
            if index!=moved:
                # Saving intentionally removes obsolete public URL hints; private
                # src, all visual properties, identity and permissions stay exact.
                retained={k:v for k,v in before.items() if k!='publicSrc'}
                self.assertEqual(retained,after,('unchanged layer',index))
        raw=app.print_center._download_artwork(proof['outputPath'])
        output=Image.open(io.BytesIO(raw))
        self.assertEqual(output.size,(2030,4241));self.assertAlmostEqual(output.info['dpi'][0],720,delta=.1)
        self.assertEqual(sha(raw),proof['outputSha'])
        self.assertEqual(app.print_center.store.job(source['id']),source)
        self.assertEqual(app.commerce.store.order(order),original);self.assertEqual(app.commerce.read(),finance)
        self.assertEqual(layered.fx.fixture.fake.calls,[])

    def test_untrusted_archive_and_changed_historical_artwork_fail_closed(self):
        from revision_artwork import render_revision
        order,job=self.prepare('camera_film');work=self.fx.open(order)
        bad=copy.deepcopy(app.order_designs.rows(order)[0]['document']);bad['objects'][0]['src']='order-design_foreign_bad.png'
        with self.assertRaises(ValueError):render_revision(app,order,bad)
        with app.print_center.store.connection(True) as db:db.execute('UPDATE print_jobs SET artwork_sha256=? WHERE id=?',('0'*64,job['id']))
        result=self.revised(order);proof=app.order_designs.rows(order)[-1]['document']['revisionPrint']
        self.assertIsNone(proof['profile']);self.assertIn('雜湊',proof['reason'])
        self.assertEqual(result['version'],2);self.assertEqual(self.fx.fixture.fake.calls,[])

    def test_optional_proof_outage_preserves_validated_draft_without_dispatch(self):
        order=self.fx.create_original();work=self.fx.open(order);candidate=self.fx.candidate(work)
        candidate['objects'][0]['left']+=4
        with mock.patch.object(app.print_center.store,'jobs_for_order',side_effect=RuntimeError('storage token must not leak')):
            result=self.fx.save(order,work,candidate)
        self.assertEqual(result.status_code,200,result.json)
        retry=self.fx.save(order,work,candidate)
        self.assertEqual(retry.status_code,200,retry.json);self.assertEqual(retry.json['hash'],result.json['hash'])
        proof=app.order_designs.rows(order)[-1]['document']['revisionPrint']
        self.assertIsNone(proof['profile']);self.assertNotIn('token',proof['reason'])
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            response=self.client.post(f'/api/admin/order-design/{order}/revision/confirm',headers=HEAD,json=self.payload(result.json))
            self.assertEqual(response.status_code,422)
        self.assertEqual(self.fx.fixture.fake.calls,[])

    def test_active_task_or_unknown_blocks_revision_confirmation(self):
        order,source=self.prepare('camera_film');saved=self.revised(order)
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            for state in ('PREPARED','QUEUED','UNKNOWN'):
                app.print_center.store.patch_job(source['id'],{'state':state})
                response=self.client.post(f'/api/admin/order-design/{order}/revision/confirm',headers=HEAD,json=self.payload(saved))
                self.assertEqual(response.status_code,422,response.json)
        self.assertEqual(self.fx.fixture.fake.calls,[])

    def test_approval_cannot_send_after_competing_task_or_newer_version(self):
        order,source=self.prepare('camera_film');saved=self.revised(order);payload=self.payload(saved)
        root=f'/api/admin/order-design/{order}/revision'
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            confirmed=self.client.post(root+'/confirm',headers=HEAD,json=payload)
            self.assertEqual(confirmed.status_code,200,confirmed.json)
            for state in ('QUEUED','UNKNOWN'):
                app.print_center.store.patch_job(source['id'],{'state':state})
                response=self.client.post(root+'/send',headers=HEAD,json=payload)
                self.assertGreaterEqual(response.status_code,400,response.json)
            app.print_center.store.patch_job(source['id'],{'state':'COMPLETED'})
            newer=self.revised(order);self.assertEqual(newer['version'],3)
            self.assertEqual(self.client.post(root+'/send',headers=HEAD,json=payload).status_code,422)
        self.assertEqual(self.fx.fixture.fake.calls,[])


if __name__=='__main__':unittest.main(verbosity=2)
