"""The real editor's Finish button saves V2, dispatches once, and returns to orders."""
import copy
import io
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
            order,source=fx.prepare(product);original=copy.deepcopy(app.commerce.store.order(order));finance=copy.deepcopy(app.commerce.read())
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
                rows=app.order_designs.rows(order)
                assert len(rows)==2 and rows[0]==original_version
                proof=rows[-1]['document']['revisionPrint']
                assert proof['profile'],proof
                file_path=urlsplit(fx.fx.fixture.fake.calls[0][1]['file']).path
                production=app.app.test_client().get(file_path)
                assert production.status_code==200,production.json
                assert fixtures.sha(production.data)==proof['outputSha']
                with Image.open(io.BytesIO(production.data)) as image:
                    assert image.size==tuple(proof['size']) and abs(image.info['dpi'][0]-720)<.1
                page.goto(editor);wait(page,"document.querySelector('#order-design-status')?.textContent.includes('正在編輯 V2')",60000)
                assert page.evaluate('canvas.getObjects()[1].toObject(CUSTOM_PROPS)')==before
                page.locator('#order-design-review').click();page.locator('#revision-compare').wait_for()
                assert not page.locator('#revision-compare input').count()
                page.locator('#revision-close').click()
                assert app.print_center.store.job(source['id'])==source
                assert app.commerce.store.order(order)==original and app.commerce.read()==finance
                assert not errors,errors
                c.close();print('LAYERED_V2_FINISH_REPRINT_OK',browser.browser_type.name,product,width,flush=True)
            finally:server.shutdown();server.server_close();fx.doCleanups()
        browser.close()


if __name__=='__main__':run()
