import base64
import copy
import io
import os
import unittest
from unittest import mock
from PIL import Image, ImageDraw
from pathlib import Path
import test_print_center as fx
from pixel_order_designs import compose, sha, png

app=fx.app
HEAD={'X-Order-Design':'1'}

def picture(size=(72,144),color=(20,90,140,255)):
    im=Image.new('RGBA',size,color);ImageDraw.Draw(im).rectangle((0,0,9,9),fill=(15,25,35,0))
    return encode(im)

def encode(im):
    out=io.BytesIO();im.save(out,'PNG',dpi=(720,720));return out.getvalue()

def data(raw):return 'data:image/png;base64,'+base64.b64encode(raw).decode()

def archive_guide(order, profile, mask, preview, product='phone_case'):
    mask_path=f'orders_{order["id"]}_sources_print.png'
    preview_path=f'orders_{order["id"]}_sources_preview.png'
    Path(app.SAVE_DIR,mask_path).write_bytes(mask)
    Path(app.SAVE_DIR,preview_path).write_bytes(preview)
    return {**order,'design_json':{'modelId':order['model_id'],'styleId':order['style_id'],
            'production':{'printW':profile['width_mm'],'printH':profile['height_mm'],'maskPath':mask_path},
            'editorContext':{'previewPath':preview_path,'printX':profile['left_mm'],'printY':profile['top_mm'],
                             'printAngle':profile['angle'],'productType':product}}}


class PixelTests(unittest.TestCase):
    def setUp(self):
        import security_perf
        security_perf._CACHE.clear();security_perf._HITS.clear()
        self.fx=fx.PrintCenterTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups);self.addCleanup(self.fx.tearDown)
        self.client=self.fx.client;self.order=self.fx.order_id
        self.raw=picture();order=app.commerce.store.order(self.order)
        Path(app.SAVE_DIR,order['print_path']).write_bytes(self.raw)
        self.original=copy.deepcopy(order);self.finance=copy.deepcopy(app.commerce.read())
        self.fx.save_profile()
        self.finance=copy.deepcopy(app.commerce.read())
        with app.app.test_request_context('/'):
            job=app.print_center.prepare(self.order,'pixel-fixture-prepare-1234')
        self.source=app.print_center.store.patch_job(job['id'],{'state':'COMPLETED','width_mm':2.54,'height_mm':5.08})
        mask=Image.new('RGBA',(74,146))
        paint=ImageDraw.Draw(mask)
        paint.rectangle((1,1,72,144),fill='white')
        paint.rectangle((3,3,5,5),fill=(0,0,0,0))
        self.original=archive_guide(order,self.source,encode(mask),encode(mask))
        self.set_order(self.original)
        self.mask_renderer=mock.patch('editable_stickers.render_print_mask',side_effect=self.render_mask_fixture)
        self.mask_renderer.start();self.addCleanup(self.mask_renderer.stop)
        self.url=f'/api/admin/order-design/{self.order}/pixel'
        self.env=mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'});self.env.start();self.addCleanup(self.env.stop)

    def set_order(self,order):
        import json
        with app.commerce.store.connection() as db:
            db.execute('UPDATE orders SET value=? WHERE id=?',(json.dumps(order),order['id']))
            db.commit()

    @staticmethod
    def render_mask_fixture(raw,size):
        mask=Image.open(io.BytesIO(raw)).convert('RGBA')
        return encode(mask.crop(mask.getchannel('A').getbbox()).resize(size))

    def open(self):
        r=self.client.post(self.url+'/open',headers=HEAD);self.assertEqual(r.status_code,200,r.json);return r.json

    def save(self,work):
        overlay=Image.new('RGBA',(72,144));ImageDraw.Draw(overlay).rectangle((20,30,29,39),fill='red')
        erase=Image.new('RGBA',(72,144));ImageDraw.Draw(erase).rectangle((40,50,44,54),fill='white')
        r=self.client.post(self.url+'/save',headers=HEAD,json={'work':work['work'],'overlay':data(encode(overlay)),'erase':data(encode(erase)),'objects':[{'type':'rect','left':20,'top':30,'width':10,'height':10,'fill':'red'}]})
        self.assertEqual(r.status_code,200,r.json);return r.json

    def test_alpha_expansion_saved_as_unprintable_draft(self):
        self.set_order({**self.original,'design_json':{}})
        first=self.open()
        overlay=Image.new('RGBA',(72,144))
        ImageDraw.Draw(overlay).rectangle((0,0,8,8),fill='red')
        erase=Image.new('RGBA',(72,144))
        result=self.client.post(self.url+'/save',headers=HEAD,json={
            'work':first['work'],'overlay':data(encode(overlay)),
            'erase':data(encode(erase)),
            'objects':[{'type':'rect','left':0,'top':0,'width':9,'height':9,'fill':'red'}]})
        self.assertEqual(result.status_code,200,result.json)
        self.assertTrue(result.json['design']['proof']['alphaExpansion'])
        self.assertIsNone(result.json['design']['profile'])
        output=self.client.get(result.json['design']['outputPath'])
        self.assertEqual(Image.open(io.BytesIO(output.data)).getpixel((3,3)),(255,0,0,255))
        blocked=self.client.post(self.url+'/confirm',headers=HEAD,json={
            'version':result.json['version'],'hash':result.json['hash'],
            'confirm':'compared-v1-v2','reason':'transparent move','costCents':100})
        self.assertEqual(blocked.status_code,422,blocked.json)
        self.assertEqual(app.commerce.read(),self.finance)
        self.assertEqual(len(app.print_center.store.jobs_for_order(self.order)),1)

    def test_print_mask_allows_blank_space_but_clips_camera_hole(self):
        first=self.open()
        overlay=Image.new('RGBA',(72,144))
        ImageDraw.Draw(overlay).rectangle((1,1,8,8),fill='red')
        erase=encode(Image.new('RGBA',(72,144)))
        saved=self.client.post(self.url+'/save',headers=HEAD,json={
            'work':first['work'],'overlay':data(encode(overlay)),'erase':data(erase),
            'objects':[{'type':'rect','left':1,'top':1,'width':8,'height':8,'fill':'red'}]}).json
        self.assertTrue(saved['design']['proof']['printMask'])
        out=png(self.client.get(saved['design']['outputPath']).data,dpi=True)
        self.assertEqual(out.getpixel((6,6)),(255,0,0,255))
        self.assertEqual(out.getpixel((3,3))[3],0)
        self.assertEqual(out.getpixel((20,20)),(20,90,140,255))
        finish=f'/api/admin/order-design/{self.order}/revision/finish'
        self.fx.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'new-mask-art','status':0}}
        with mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true'}):
            result=self.client.post(finish,headers=HEAD,json={key:saved[key] for key in ('version','hash')})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(len(self.fx.fake.calls),1)
        self.assertEqual(app.commerce.read(),self.finance)

    def test_private_extract_and_lightweight_preview(self):
        first=self.open()
        result=self.client.post(self.url+'/extract',headers=HEAD,json={
            'work':first['work'],'x':22,'y':31})
        self.assertEqual(result.status_code,200,result.json)
        self.assertEqual(result.json['status'],'success')
        self.assertGreater(result.json['pixels'],100)
        self.assertTrue(result.json['cutout'].startswith('data:image/png;base64,'))
        preview=self.client.get(first['design']['previewPath'])
        self.assertEqual(preview.status_code,200)
        self.assertEqual(Image.open(io.BytesIO(preview.data)).size,(72,144))
        blocked=self.client.post(self.url+'/extract',json={
            'work':first['work'],'x':22,'y':31})
        self.assertEqual(blocked.status_code,403)
        self.assertEqual(app.commerce.store.order(self.order),self.original)

    def test_catalog_guide_requires_frozen_geometry_and_valid_mask(self):
        from order_cutline import GEOMETRY
        self.original={**self.original,'design_json':{}}
        self.set_order(self.original)
        work=self.open()
        order=app.commerce.store.order(self.order)
        production={**dict(zip(('print_w','print_h','print_x','print_y','print_angle'),
                               (self.source[key] for key in GEOMETRY))),
                    'print_line_img':'fixture://print.png','preview_mask_img':'fixture://preview.png'}
        shop={'models':[{'id':order['model_id'],'case_profiles':{order['style_id']:production}}]}
        mask=Image.new('RGBA',(88,164))
        ImageDraw.Draw(mask).rectangle((8,10,79,153),fill='white')
        preview=Image.new('RGBA',(88,164))
        ImageDraw.Draw(preview).rectangle((0,0,87,163),outline='red',width=3)
        images={'fixture://print.png':encode(mask),'fixture://preview.png':encode(preview)}
        with mock.patch.object(app,'cloud_get_json',return_value=shop), mock.patch(
                'order_cutline.public_image',side_effect=lambda _,url:images[url]):
            url=work['design']['guidePath']
            response=self.client.get(url)
            guide=response.json['guide']
            self.assertEqual(response.status_code,200)
            self.assertEqual(app.app.test_client().get(url).status_code,401)
            self.assertEqual(guide['source'],'catalog')
            self.assertFalse(guide['printReady'])
            self.assertEqual(guide['crop'],[8/88,10/164,72/88,144/164])
            self.assertEqual(Image.open(io.BytesIO(base64.b64decode(guide['preview'].split(',')[1]))).getpixel((0,0)),
                             (255,0,0,255))
            archived=archive_guide({**order,'id':'same-sku-history'},self.source,
                                   images['fixture://print.png'],images['fixture://preview.png'])
            with mock.patch('order_cutline.catalog_archives',return_value=[archived]):
                self.assertTrue(self.client.get(url).json['guide']['printReady'])
                archived['design_json']['editorContext']['printX']+=1
                self.assertFalse(self.client.get(url).json['guide']['printReady'])
            production['print_x']+=1
            mismatch=self.client.get(url).json
            self.assertIsNone(mismatch['guide'])
            self.assertIn('座標',mismatch['notice'])
            production['print_x']-=1
            ImageDraw.Draw(mask).rectangle((40,80,55,100),fill=(0,0,0,0))
            images['fixture://print.png']=encode(mask)
            self.assertIn('透明範圍',self.client.get(url).json['notice'])
        self.assertEqual(app.commerce.store.order(self.order),self.original)
        self.assertEqual(self.fx.fake.calls,[])
        self.assertEqual(app.commerce.read(),self.finance)

    def test_pixels_no_expansion_and_wrong_size(self):
        overlay=Image.new('RGBA',(72,144),(200,0,0,255));erase=Image.new('RGBA',(72,144))
        out,proof=compose(self.raw,encode(overlay),encode(erase));result=Image.open(io.BytesIO(out))
        self.assertEqual(result.getpixel((0,0)),(15,25,35,0))
        self.assertEqual(result.size,(72,144));self.assertAlmostEqual(result.info['dpi'][0],720,delta=.1)
        with self.assertRaises(ValueError):compose(self.raw,picture((71,144)),encode(erase))

    def test_mask_applies_antialias_once_to_changed_pixels(self):
        base=Image.new('RGBA',(6,6),(40,50,60,128))
        base.putpixel((1,1),(15,25,35,0))
        overlay=Image.new('RGBA',base.size)
        overlay.putpixel((1,1),(255,0,0,128))
        overlay.putpixel((2,2),(255,0,0,128))
        alpha=Image.new('L',base.size,128)
        out,_=compose(encode(base),encode(overlay),encode(Image.new('RGBA',base.size)),print_alpha=alpha)
        result=png(out,dpi=True)
        self.assertEqual(result.getpixel((1,1)),(255,0,0,64))
        self.assertEqual(result.getpixel((2,2))[3],128)
        self.assertEqual(result.getpixel((0,0)),base.getpixel((0,0)))

    def test_remake_chain_keeps_commerce_and_is_idempotent(self):
        receive='/api/Device/receiveTask'
        saved=self.save(self.open())
        payload={key:saved[key] for key in ('version','hash')}
        finish=f'/api/admin/order-design/{self.order}/revision/finish'
        with mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true'}):
            self.fx.fake.responses[receive]={'code':0,'data':{'taskid':'remake-b','status':0}}
            result=self.client.post(finish,headers=HEAD,json=payload)
            self.assertEqual(result.status_code,200,result.json)
            child=result.json['orderId'];self.assertTrue(child.startswith('MK-'))
            self.assertEqual(self.client.post(finish,headers=HEAD,json=payload).json,result.json)
            order=app.commerce.store.order(child)
            self.assertEqual((order['remake_source_id'],order['total'],order['unit_price']),(self.order,0,0))
            self.assertEqual(order['customer_name'],self.original['customer_name'])
            self.assertEqual(self.client.get('/api/admin/print/recent-revision-order').json['order_id'],child)
            private=f'/api/admin/order_file/{child}/print'
            self.assertEqual(app.app.test_client().get(private).status_code,401)
            self.assertEqual(sha(self.client.get(private).data),saved['design']['outputSha'])
            thumb = f'/api/admin/order_file/{child}/preview'
            self.assertEqual(app.app.test_client().get(thumb).status_code,401)
            self.assertNotEqual(order['mockup_path'], order['print_path'])
            self.assertEqual(self.client.get(thumb).data, Path(app.SAVE_DIR,order['mockup_path']).read_bytes())
            with Image.open(io.BytesIO(self.client.get(thumb).data)) as preview:
                self.assertEqual(preview.size, (74,146))
            self.url=f'/api/admin/order-design/{child}/pixel'
            next_saved=self.save(self.open())
            self.fx.fake.responses[receive]={'code':0,'data':{'taskid':'remake-c','status':0}}
            result=self.client.post(f'/api/admin/order-design/{child}/revision/finish',headers=HEAD,
                                    json={key:next_saved[key] for key in ('version','hash')})
            self.assertEqual(result.status_code,200,result.json)
            grandchild=result.json['orderId']
            self.assertNotEqual(grandchild,child)
            self.assertEqual(app.commerce.store.order(grandchild)['remake_source_id'],child)
            self.assertEqual(len(app.commerce.store.orders_between(0,9999999999)),1)
        self.assertEqual([path for path,_ in self.fx.fake.calls],[receive,receive])
        self.assertEqual(len({payload['order_id'] for _,payload in self.fx.fake.calls}),2)
        self.assertEqual(app.commerce.store.order(self.order),self.original)
        self.assertEqual(app.commerce.read(),self.finance)
        self.assertEqual(app.print_center.store.job(self.source['id']),self.source)
        for status, expected in ((1,'列印中'),(2,'已完成'),(1,'已完成')):
            self.assertEqual(self.fx.callback('remake-b',status,str(expected)).status_code,200)
            self.assertEqual(app.commerce.store.order(child)['status'],expected)
        filtered=self.client.get('/api/admin/get_orders',query_string={'status':'已完成'}).json['data']
        self.assertIn(child,{row['order_id'] for row in filtered})
        self.assertEqual(app.commerce.store.order(self.order),self.original)
        for field in ('skus','order_finance','ledger'):
            self.assertEqual(app.commerce.read().get(field),self.finance.get(field))

    def test_remake_vendor_timeout_keeps_child_and_only_reconciles(self):
        receive='/api/Device/receiveTask'
        lookup='/api/Device/getAllTasks'
        saved=self.save(self.open());payload={key:saved[key] for key in ('version','hash')}
        finish=f'/api/admin/order-design/{self.order}/revision/finish'
        with mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true'}):
            self.fx.fake.timeout_paths.add(receive)
            first=self.client.post(finish,headers=HEAD,json=payload)
            self.assertEqual(first.json['code'],'RECONCILE_REQUIRED',first.json)
            child=first.json['orderId']
            self.assertEqual(app.commerce.store.order(child)['remake_source_id'],self.order)
            self.assertEqual(app.print_center.store.jobs_for_order(child)[0]['state'],'UNKNOWN')
            self.fx.fake.responses[lookup]={'code':0,'data':{'list':[]}}
            self.assertEqual(self.client.post(finish,headers=HEAD,json=payload).json['orderId'],child)
            external=self.fx.fake.calls[0][1]['order_id']
            self.fx.fake.responses[lookup]={'code':0,'data':{'list':[{'order_id':external,'taskid':'located-remake','status':0}]}}
            accepted=self.client.post(finish,headers=HEAD,json=payload)
            self.assertEqual(accepted.json['vendorTaskId'],'located-remake')
            self.assertEqual(accepted.json['orderId'],child)
            self.assertEqual(self.client.post(finish,headers=HEAD,json=payload).json,accepted.json)
        self.assertEqual([path for path,_ in self.fx.fake.calls],[receive,lookup,lookup])
        self.assertEqual(app.commerce.read(),self.finance)

    def test_background_does_not_extend_original_alpha(self):
        transparent=encode(Image.new('RGBA',(72,144)))
        erase=Image.new('RGBA',(72,144))
        ImageDraw.Draw(erase).rectangle((29,29,31,31),fill='white')
        output,_=compose(self.raw,transparent,encode(erase),backdrop=('#ff0000',1))
        result=Image.open(io.BytesIO(output))
        self.assertEqual(result.getpixel((0,0)),(15,25,35,0))
        self.assertEqual(result.getpixel((20,20)),(20,90,140,255))
        self.assertEqual(result.getpixel((30,30)),(255,0,0,255))

    def test_16_bit_color_is_not_silently_reduced(self):
        import struct,zlib
        def chunk(name,value):return struct.pack('>I',len(value))+name+value+struct.pack('>I',zlib.crc32(name+value))
        raw=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',1,1,16,6,0,0,0))+chunk(b'IDAT',zlib.compress(b'\x00'+b'\x00\xff'*4))+chunk(b'IEND',b'')
        with self.assertRaisesRegex(ValueError,'色深'):png(raw)

    def test_version_compare_confirm_send_no_business_changes(self):
        first=self.open();second=self.save(first);self.assertEqual(second['version'],2)
        output=self.client.get(second['design']['outputPath']).data
        im=Image.open(io.BytesIO(output));self.assertEqual(im.getpixel((11,11)),(20,90,140,255));self.assertEqual(im.getpixel((22,32)),(255,0,0,255));self.assertEqual(im.getpixel((42,52))[3],0)
        payload={'version':2,'hash':second['hash'],'confirm':'compared-v1-v2','reason':'貼紙遮蓋','costCents':2500}
        r=self.client.post(self.url+'/confirm',headers=HEAD,json=payload);self.assertEqual(r.status_code,200,r.json)
        again=self.client.post(self.url+'/confirm',headers=HEAD,json=payload);self.assertEqual(r.json['jobId'],again.json['jobId'])
        self.assertEqual(self.fx.fake.calls,[])
        self.assertEqual(app.print_center.store.job(self.source['id']),self.source)
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            app.print_center.store.patch_job(r.json['jobId'],{'left_mm':self.source['left_mm']+1})
        self.assertEqual(app.print_center.store.job(r.json['jobId'])['left_mm'],self.source['left_mm'])
        self.fx.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'pixel-fixture-task','status':0}}
        for _ in range(2):
            sent=self.client.post(self.url+'/send',headers=HEAD,json=payload);self.assertEqual(sent.status_code,200,sent.json)
        self.assertEqual(len(self.fx.fake.calls),1)
        self.assertEqual(app.commerce.store.order(self.order),self.original);self.assertEqual(app.commerce.read(),self.finance)
        self.assertEqual(app.print_center.store.job(self.source['id']),self.source)
        self.assertEqual(self.open()['version'],2)

    def test_auth_missing_evidence_stale_save(self):
        self.assertEqual(app.app.test_client().post(self.url+'/open',headers=HEAD).status_code,401)
        self.assertEqual(self.client.post(self.url+'/open').status_code,403)
        with app.print_center.store.connection(True) as db:db.execute('UPDATE print_jobs SET artwork_sha256=? WHERE id=?',('0'*64,self.source['id']))
        first=self.open();self.assertIsNone(first['design']['profile']);second=self.save(first)
        self.assertEqual(self.client.get(first['design']['basePath']).data,self.raw)
        r=self.client.post(self.url+'/confirm',headers=HEAD,json={'version':2,'hash':second['hash']});self.assertEqual(r.status_code,422)
        anonymous=app.app.test_client();self.assertEqual(anonymous.get(first['design']['basePath']).status_code,401)
        stale={**first,'work':self.open()['work']};self.save(stale)
        r=self.client.post(self.url+'/save',headers=HEAD,json={'work':second['work'],'overlay':data(picture()),'erase':data(encode(Image.new('RGBA',(72,144)))),'objects':[]})
        self.assertEqual(r.status_code,409,r.json)

    def test_unknown_send_does_not_submit_again(self):
        second=self.save(self.open());payload={'version':2,'hash':second['hash'],'confirm':'compared-v1-v2','reason':'修補','costCents':0}
        self.assertEqual(self.client.post(self.url+'/confirm',headers=HEAD,json=payload).status_code,200)
        self.fx.fake.timeout_paths.add('/api/Device/receiveTask')
        self.assertEqual(self.client.post(self.url+'/send',headers=HEAD,json=payload).status_code,503)
        replay=self.client.post(self.url+'/send',headers=HEAD,json=payload)
        self.assertEqual(replay.status_code,200);self.assertEqual(replay.json['state'],'UNKNOWN')
        self.assertEqual(len(self.fx.fake.calls),1)
        self.assertEqual(app.print_center.store.jobs_for_order(self.order)[0]['state'],'UNKNOWN')

    def test_active_original_blocks_confirmation_and_feature_default_off(self):
        second=self.save(self.open());payload={'version':2,'hash':second['hash'],'confirm':'compared-v1-v2','reason':'修補','costCents':0}
        app.print_center.store.patch_job(self.source['id'],{'state':'UNKNOWN'})
        self.assertEqual(self.client.post(self.url+'/confirm',headers=HEAD,json=payload).status_code,422)
        with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'false'}):
            self.assertEqual(self.client.post(self.url+'/send',headers=HEAD,json=payload).status_code,422)
        self.assertEqual(self.fx.fake.calls,[])

if __name__=='__main__':unittest.main(verbosity=2)
