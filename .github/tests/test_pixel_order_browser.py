"""Existing storefront tools, isolated native PNGs and fake vendor only."""
import os,sys,io,threading,time,copy,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT));os.chdir(ROOT)
from PIL import Image,ImageDraw
from unittest.mock import patch
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
import test_pixel_orders as fixtures
from order_cutline import GEOMETRY
from test_order_design_browser import wait
from admin_perf_patch import install as install_admin_perf
install_admin_perf(fixtures.app)

def run():
    with sync_playwright() as p:
        browser=getattr(p,os.environ.get('BROWSER_ENGINE','webkit')).launch()
        for size,width,archived in (((2030,4241),390,True),((1899,1049),1280,False)):
            fx=fixtures.PixelTests();fx.setUp();app=fixtures.app
            order=app.commerce.store.order(fx.order);raw=fixtures.picture(size)
            Path(app.SAVE_DIR,order['print_path']).write_bytes(raw)
            with app.print_center.store.connection(True) as db:
                db.execute('UPDATE print_jobs SET artwork_sha256=?,width_mm=?,height_mm=? WHERE id=?',(fixtures.sha(raw),size[0]*25.4/720,size[1]*25.4/720,fx.source['id']))
            original_job=app.print_center.store.job(fx.source['id']);finance=copy.deepcopy(app.commerce.read())
            frame=(180,240) if archived else (156,87)
            cutline=Image.new('RGBA',frame)
            ImageDraw.Draw(cutline).rectangle((8,5,frame[0]-6,frame[1]-4),fill=(0,255,0,96))
            preview=Image.new('RGBA',frame)
            ImageDraw.Draw(preview).rectangle((0,0,frame[0]-1,frame[1]-1),outline=(230,80,20,255),width=3)
            cutline_path=f'orders_{fx.order}_sources_archived.png'
            if archived:
                preview_path=f'orders_{fx.order}_sources_preview.png'
                Path(app.SAVE_DIR,cutline_path).write_bytes(fixtures.encode(cutline))
                Path(app.SAVE_DIR,preview_path).write_bytes(fixtures.encode(preview))
                order['design_json']={'modelId':order['model_id'],'styleId':order['style_id'],
                    'production':{'printW':original_job['width_mm'],'printH':original_job['height_mm'],'maskPath':cutline_path},
                    'editorContext':{'previewPath':preview_path,'printX':original_job['left_mm'],
                                     'printY':original_job['top_mm'],'printAngle':original_job['angle']}}
            else:
                order['design_json']={}
                shop,_=fx.fx.shop_snapshot()
                model=next(m for m in shop['models'] if m['id']==order['model_id'])
                model.update(product_type='camera_film',direct_style_id=order['style_id'])
                production=model['case_profiles'][order['style_id']]
                production.update(zip(('print_w','print_h','print_x','print_y','print_angle'),
                                      (original_job[key] for key in GEOMETRY)))
                read_config=app.cloud_get_json
                config=patch.object(app,'cloud_get_json',side_effect=lambda key,*a,**kw:
                                    shop if key=='shop_data' else read_config(key,*a,**kw))
                config.start();fx.addCleanup(config.stop)
                sources={production['print_line_img']:fixtures.encode(cutline),production['preview_mask_img']:fixtures.encode(preview)}
                provider=patch('order_cutline.public_image',side_effect=lambda _,url:sources[url])
                provider.start();fx.addCleanup(provider.stop)
            with app.commerce.store.connection() as db:
                db.execute('UPDATE orders SET value=? WHERE id=?',(json.dumps(order),fx.order))
                db.commit()
            server=make_server('127.0.0.1',0,app.app,threaded=True);threading.Thread(target=server.serve_forever,daemon=True).start();base='http://127.0.0.1:'+str(server.server_port)
            def context(width):
                c=browser.new_context(viewport={'width':width,'height':844},has_touch=width==390)
                c.add_cookies([{'name':k.key,'value':k.value,'url':base} for k in fx.client._cookies.values()]);return c
            try:
                evidence=ROOT/'__pycache__'/'pixel-evidence';evidence.mkdir(exist_ok=True)
                c=context(width);page=c.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.on('response',lambda r:print('HTTP_ERROR',r.url,r.text()[:500],flush=True) if r.status>=400 and '/pixel/' in r.url else None)
                page.goto(base+'/admin/order-design/'+fx.order)
                page.locator('#pixel-status').filter(has_text='正在編輯 V1').wait_for()
                assert '?pixel=1' in page.url
                assert page.locator('#pixel-tools').count()==0
                expected_alt='原訂單商品預覽' if archived else '商品後台上傳的預覽'
                page.get_by_role('img',name=expected_alt,exact=True).wait_for()
                wait(page,"document.querySelector('#phone-mask')?.complete")
                assert page.locator('#phone-mask').evaluate("img=>img.naturalWidth>0&&getComputedStyle(img).pointerEvents==='none'")
                assert page.locator('#print-area-guide').evaluate("img=>getComputedStyle(img).pointerEvents==='none'")
                assert page.locator('#phone-mask').evaluate("img=>img.getBoundingClientRect().width>document.querySelector('#main-canvas').getBoundingClientRect().width")
                assert page.evaluate('canvas.getObjects().length')==0
                assert page.evaluate('canvas.backgroundImage.selectable===false')
                assert page.locator('#canvas-shell').evaluate("el=>getComputedStyle(el).borderRadius==='0px'")
                assert page.locator('#safe-guide').evaluate("el=>getComputedStyle(el).display==='none'")
                page.locator('#page-editor .toolbar button[onclick="openBackgroundSheet()"]').click()
                page.locator('#bg-grid .bg-swatch').nth(2).click()
                wait(page,"canvas.getObjects().some(obj=>obj.pixelBackdrop?.color==='#fff7f1')")
                page.locator('#sheet-background .sheet-close').click()
                page.evaluate('undoCanvas()')
                wait(page,'!restoringHistory && canvas.getObjects().length===0')
                # Actual existing text and image tools remain available; original is never an object.
                page.evaluate('openTextSheet()');page.locator('#text-input').fill('修補');page.locator('#text-font').select_option('jf-openhuninn');page.locator('#text-size').fill('16')
                page.get_by_role('button',name='新增文字',exact=True).click();wait(page,'canvas.getObjects().length===1')
                page.locator('#photo-input').set_input_files({'name':'fixture.png','mimeType':'image/png','buffer':fixtures.picture((30,30))})
                wait(page,'canvas.getObjects().length===2')
                page.evaluate('async url=>{await addStickerImage(url)}',fixtures.data(fixtures.picture((30,30))))
                wait(page,'canvas.getObjects().length===3')
                page.evaluate("()=>{canvas.getObjects().forEach(o=>{o.set({left:110,top:30,scaleX:1,scaleY:1});});recordHistory();}")
                page.get_by_role('button',name='新增局部遮蓋',exact=True).click()
                page.get_by_role('button',name='新增擦除區（可移動／縮放）',exact=True).click()
                page.evaluate("()=>{const o=canvas.getObjects().find(o=>o.pixelErase);o.set({left:80,top:80,width:20,height:20});canvas.fire('object:modified',{target:o});}")
                page.evaluate("()=>{recordHistory();const o=canvas.getObjects().find(o=>o.pixelErase);o.set('left',90);recordHistory();undoCanvas();}")
                wait(page,"!restoringHistory && canvas.getObjects().find(o=>o.pixelErase)?.left===80")
                page.evaluate('redoCanvas()');wait(page,"!restoringHistory && canvas.getObjects().find(o=>o.pixelErase)?.left===90")
                assert page.evaluate('canvas.backgroundImage.selectable===false && !canvas.clipPath'),page.evaluate('({selectable:canvas.backgroundImage?.selectable,clip:canvas.clipPath?.toObject()})')
                # Hidden additions must not appear in the final PNG, including below the edited region.
                page.evaluate("()=>{canvas.add(new fabric.Rect({left:0,top:canvas.height*.8,width:canvas.width,height:canvas.height*.2,fill:'red',visible:false}));}")
                fx.fx.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'pixel-browser-'+str(size[0]),'status':0}}
                with patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true'}):
                    with page.expect_response(lambda response: response.url.endswith('/revision/finish'),timeout=140000) as sent:
                        page.locator('#page-editor .done').dblclick()
                assert sent.value.ok,sent.value.json()
                page.wait_for_url(base+'/admin',timeout=30000)
                notice=page.locator('#bf-order-revision-sent')
                notice.wait_for()
                assert 'pixel-browser-'+str(size[0]) in notice.inner_text()
                children=[row['id'] for row in app.commerce.store.local_orders() if row.get('remake_source_id')==fx.order]
                assert len(children)==1
                child=children[0]
                child_card=page.locator('.bf-order-card').first
                child_card.get_by_role('button',name='查看來源訂單').wait_for()
                assert child in child_card.inner_text() and '重製訂單' in child_card.inner_text()
                assert fx.order in child_card.inner_text()
                page.reload()
                child_card.get_by_role('button',name='查看來源訂單').wait_for()
                assert child in child_card.inner_text()
                versions=app.order_designs.rows(fx.order);d=versions[-1]['document']
                out=Image.open(io.BytesIO(fixtures.app.print_center._download_artwork(d['outputPath'])))
                before=Image.open(io.BytesIO(raw));assert out.size==size and abs(out.info['dpi'][0]-720)<.1
                vendor_file=urlsplit(fx.fx.fake.calls[0][1]['file']).path
                actual=app.app.test_client().get(vendor_file)
                assert actual.status_code==200 and fixtures.sha(actual.data)==d['outputSha']
                box=d['proof']['bounds'];assert box
                # Entire unedited lower half must be identical, including all RGBA channels.
                assert out.crop((0,int(size[1]*.8),size[0],size[1])).tobytes()==before.crop((0,int(size[1]*.8),size[0],size[1])).tobytes()
                page.screenshot(path=str(evidence/(browser.browser_type.name+'-'+str(size[0])+'-editor.png')))
                c.close();c=context(1280 if width==390 else 390);page=c.new_page();page.goto(base+'/admin/order-design/'+child)
                wait(page,"document.querySelector('#pixel-status')?.textContent.includes('正在編輯 V1')")
                page.get_by_role('img',name=expected_alt,exact=True).wait_for()
                assert page.evaluate('canvas.getObjects().length')==6
                page.locator('#pixel-review').click();page.locator('#pixel-compare').wait_for()
                page.screenshot(path=str(evidence/(browser.browser_type.name+'-'+str(size[0])+'-compare.png')))
                assert not page.locator('#pixel-compare input').count()
                assert [path for path,_ in fx.fx.fake.calls]==['/api/Device/receiveTask']
                assert app.commerce.store.order(fx.order)==order and app.commerce.read()==finance
                assert app.print_center.store.job(fx.source['id'])==original_job
                assert not errors,errors
                page.screenshot(path=str(evidence/(browser.browser_type.name+'-'+str(size[0])+'.png')))
                c.close();print('PIXEL_REMAKE_720_DPI_OK',browser.browser_type.name,size,width,flush=True)
            finally:server.shutdown();server.server_close();fx.doCleanups()
        browser.close()

if __name__=='__main__':run()
