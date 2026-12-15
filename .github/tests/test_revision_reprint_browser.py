"""The real editor's Finish button saves V2, dispatches once, and returns to orders."""
import copy
import io
import json
import os
import sys
import threading
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT));os.chdir(ROOT)
from playwright.sync_api import sync_playwright
from PIL import Image
from werkzeug.serving import make_server
import test_revision_reprints as fixtures
from test_order_design_browser import wait
from admin_perf_patch import install as install_admin_perf
install_admin_perf(fixtures.app)


def run():
    with sync_playwright() as p:
        browser=getattr(p,os.environ.get('BROWSER_ENGINE','webkit')).launch()
        for product,width in (('phone_case',390),('camera_film',1280)):
            fx=fixtures.RevisionReprintTests();fx.setUp();app=fixtures.app
            # Independent photo and text layers (an editable speech-bubble pair
            # intentionally moves both members together and is covered elsewhere).
            for item,role in zip(fx.fx.draft['objects'],('photo','text')):
                item['role']=role;item.pop('editableStickerId',None);item.pop('editableStickerInstanceId',None)
            order,source=fx.prepare(product)
            newer=fx.fx.fixture.order_id
            original=copy.deepcopy(app.commerce.store.order(order))
            original['created_at_unix']-=86400*30
            with app.commerce.store.connection() as db:
                db.execute('UPDATE orders SET value=? WHERE id=?',(json.dumps(original),order))
                db.commit()
            finance=copy.deepcopy(app.commerce.read())
            order_ids={row['id'] for row in app.commerce.store.local_orders()}
            server=make_server('127.0.0.1',0,app.app,threaded=True);threading.Thread(target=server.serve_forever,daemon=True).start();base='http://127.0.0.1:'+str(server.server_port)
            def context():
                c=browser.new_context(viewport={'width':width,'height':844},has_touch=width==390)
                c.add_cookies([{'name':k.key,'value':k.value,'url':base} for k in fx.client._cookies.values()]);return c
            try:
                c=context();page=c.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.on('console',lambda message:print('BROWSER_ERROR',message.text,flush=True) if message.type=='error' else None)
                editor=base+'/admin/order-design/'+order
                page.goto(editor);wait(page,"document.querySelector('#page-editor .done')?.disabled===false && document.querySelector('#order-design-save')?.disabled===false",60000)
                before=page.evaluate('canvas.getObjects()[1].toObject(CUSTOM_PROPS)')
                original_version=copy.deepcopy(app.order_designs.rows(order)[0])
                page.evaluate("()=>{const o=canvas.getObjects()[0];o.set('left',o.left+5);canvas.fire('object:modified',{target:o});canvas.renderAll();}")
                with mock.patch.dict(os.environ,{'ORDER_PIXEL_REPRINT_ENABLED':'true'}):
                    fx.fx.fixture.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'revision-browser-'+product,'status':0}}
                    with page.expect_response(lambda response: response.url.endswith('/revision/finish'),timeout=180000) as sent:
                        page.locator('#page-editor .done').dblclick()
                    assert sent.value.ok,sent.value.json()
                    page.wait_for_url(base+'/admin',timeout=30000)
                    notice=page.locator('#bf-order-revision-sent')
                    notice.wait_for()
                    assert 'revision-browser-'+product in notice.inner_text()
                    assert [path for path,_ in fx.fx.fixture.fake.calls]==['/api/Device/receiveTask']
                page.locator('#view-orders.active').wait_for()
                page.locator(f'[data-order-history="{newer}"]').wait_for()
                assert not page.get_by_text('最近送印的修改訂單',exact=True).count()
                assert not page.locator(f'[data-order-history="{order}"]').count()
                page.locator('[data-range="all"]').click()
                card=page.locator('.bf-order-card').filter(has_text=order)
                card.get_by_role('link',name='最新生產圖 V2').wait_for()
                assert newer in page.locator('.bf-order-card').first.locator('.bf-order-id').inner_text()
                assert order in card.locator('.bf-order-id').inner_text()
                assert '最近修改' in card.inner_text() and '最近傳送' in card.inner_text()
                assert 'revision-browser-'+product in card.inner_text()
                assert '等待銳印確認' in card.inner_text()
                assert page.locator(f'[data-order-history="{newer}"]').count()==1
                card.get_by_text('版本與送印紀錄',exact=True).click()
                history=card.locator('[data-history-body]')
                history.get_by_text('V1（原始設計）',exact=False).wait_for()
                assert '第 2 次 · V2' in history.inner_text()
                assert '第 1 次 · 原訂單' in history.inner_text()
                image_url=card.get_by_role('link',name='最新生產圖 V2').get_attribute('href')
                assert card.locator('img').get_attribute('src').endswith('/2/outputPreview')
                assert card.locator('img').evaluate('async image=>{await image.decode();return image.naturalWidth>0}')
                page.reload()
                if width==390:
                    page.locator('#admin-menu-toggle').click()
                page.locator('.nav button[data-view="orders"]').click()
                page.locator(f'[data-order-history="{newer}"]').wait_for()
                assert not card.count()
                page.locator('[data-range="all"]').click()
                card.get_by_role('link',name='最新生產圖 V2').wait_for()
                assert page.locator(f'[data-order-history="{order}"]').count()==1
                page.locator('#bf-order-search').fill(newer)
                wait(page,f"document.querySelectorAll('.bf-order-card').length===1 && document.querySelector('.bf-order-card .bf-order-id')?.textContent.includes('{newer}')")
                assert page.locator('.bf-order-card').count()==1
                rows=app.order_designs.rows(order)
                assert len(rows)==2 and rows[0]==original_version
                proof=rows[-1]['document']['revisionPrint']
                assert proof['profile'],proof
                file_path=urlsplit(fx.fx.fixture.fake.calls[0][1]['file']).path
                production=app.app.test_client().get(file_path)
                assert production.status_code==200,production.json
                assert fixtures.sha(production.data)==proof['outputSha']
                latest=page.request.get(base+image_url)
                assert latest.ok and latest.body()==production.data
                with Image.open(io.BytesIO(production.data)) as image:
                    assert image.size==tuple(proof['size']) and abs(image.info['dpi'][0]-720)<.1
                page.goto(editor);wait(page,"document.querySelector('#order-design-status')?.textContent.includes('正在編輯 V2')",60000)
                assert page.evaluate('canvas.getObjects()[1].toObject(CUSTOM_PROPS)')==before
                page.locator('#order-design-review').click();page.locator('#revision-compare').wait_for()
                assert not page.locator('#revision-compare input').count()
                page.locator('#revision-close').click()
                assert app.print_center.store.job(source['id'])==source
                assert app.commerce.store.order(order)==original and app.commerce.read()==finance
                assert {row['id'] for row in app.commerce.store.local_orders()}==order_ids
                assert [path for path,_ in fx.fx.fixture.fake.calls]==['/api/Device/receiveTask']
                assert not errors,errors
                c.close();print('LAYERED_V2_FINISH_REPRINT_OK',browser.browser_type.name,product,width,flush=True)
                remake_context=context();page=remake_context.new_page()
                page.goto(editor)
                wait(page,"document.querySelector('#order-design-status')?.textContent.includes('正在編輯 V2')",60000)
                page.evaluate("()=>{const layer=canvas.getObjects()[0];layer.set('left',layer.left+7);canvas.fire('object:modified',{target:layer});}")
                with mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true','ORDER_PIXEL_REPRINT_ENABLED':'true'}):
                    fx.fx.fixture.fake.responses['/api/Device/receiveTask']={'code':0,'data':{'taskid':'mk-browser-'+product,'status':0}}
                    with page.expect_response(lambda response:response.url.endswith('/revision/finish'),timeout=180000) as sent:
                        page.locator('#page-editor .done').dblclick()
                    assert sent.value.ok,sent.value.json()
                    page.wait_for_url(base+'/admin')
                    children=[row for row in app.commerce.store.local_orders() if row.get('remake_source_id')==order]
                    assert len(children)==1,children
                    child=children[0]['id']
                    card=page.locator('.bf-order-card').filter(has_text=child)
                    card.get_by_text('重製訂單',exact=True).wait_for()
                    assert order in card.inner_text()
                    child_preview = f'/api/admin/order_file/{child}/preview'
                    assert card.get_by_role('link', name='修改後預覽').get_attribute('href') == child_preview
                    assert card.get_by_alt_text('修改後預覽').get_attribute('src') == child_preview
                    assert card.locator('img').evaluate('async image=>{await image.decode();return image.naturalWidth>0}')
                    assert not page.get_by_text('最近送印的修改訂單',exact=True).count()
                    evidence=os.environ.get('REMAKE_EVIDENCE_DIR')
                    if evidence:
                        Path(evidence).mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=str(Path(evidence)/f'mk-list-{browser.browser_type.name}-{product}.png'))
                    preview=page.request.get(base+f'/api/admin/order_file/{child}/preview')
                    print_file=page.request.get(base+f'/api/admin/order_file/{child}/print')
                    assert preview.ok and print_file.ok and preview.body()!=print_file.body()
                    assert preview.body() == (Path(app.SAVE_DIR)/children[0]['mockup_path']).read_bytes()
                    assert preview.body() != (Path(app.SAVE_DIR)/original['mockup_path']).read_bytes()
                    with Image.open(io.BytesIO(print_file.body())) as im:
                        assert abs(im.info['dpi'][0]-720)<.1
                    page.goto(base+'/admin/order-design/'+child)
                    wait(page,"document.querySelector('#order-design-status')?.textContent.includes('正在編輯 V1')",60000)
                    assert page.evaluate('canvas.getObjects()[0].left')==original_version['document']['objects'][0]['left']+12
                assert app.commerce.store.order(order)==original and app.commerce.read()==finance
                assert [path for path,_ in fx.fx.fixture.fake.calls]==['/api/Device/receiveTask']*2
                remake_context.close()
                print('MK_FRESH_PREVIEW_UNIFIED_LIST_REOPEN_OK',browser.browser_type.name,product,width,flush=True)
            finally:server.shutdown();server.server_close();fx.doCleanups()
        browser.close()


if __name__=='__main__':run()
