"""Protected checkout gate: real browser + HTTP + files + SQLite; no live services."""
import base64
import copy
import io
import os
import random
import sys
import threading
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.pop('SUPABASE_URL', None)
os.environ.pop('SUPABASE_SERVICE_ROLE_KEY', None)
os.environ['SESSION_COOKIE_SECURE'] = 'false'

from PIL import Image
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
import test_multilayer_templates as fixture


def run():
    fx = fixture.MultilayerTests()
    fx.setUp()
    app = fixture.app
    raw = io.BytesIO()
    Image.new('RGBA', (2030, 4241), (224, 100, 150, 128)).save(raw, 'PNG', dpi=(720, 720))
    artwork = 'data:image/png;base64,' + base64.b64encode(raw.getvalue()).decode()
    # Keep a large, lossless RGBA file separate from the small preview.
    large = io.BytesIO()
    case = Image.new('RGBA', (2030, 4241), (224, 100, 150, 128))
    case.paste(Image.frombytes('RGBA', (2030, 1900), random.Random(42).randbytes(2030 * 1900 * 4)), (0, 0))
    case.save(large, 'PNG', dpi=(720, 720), compress_level=1)
    assert 10 * 1024**2 < large.tell() < 24 * 1024**2, large.tell()
    print('CHECKOUT_FIXTURE_PNG_BYTES', large.tell(), flush=True)
    case.close()
    photo = 'data:image/png;base64,' + base64.b64encode(fixture.fixture.image()).decode()
    mixed = {'version': '5.3.1', 'objects': [
        {'type': 'image', 'role': 'photo', 'src': photo},
        {'type': 'image', 'role': 'sticker', 'src': photo},
        {'type': 'textbox', 'text': '正常送單', 'fontFamily': 'Arial'},
    ]}
    removed = copy.deepcopy(mixed)
    removed['objects'][0].update(aiBackgroundRemoved=True, aiRemovalMode='general')
    legacy = copy.deepcopy(mixed)
    legacy.update(template_version=2)
    legacy['objects'][0].update(role='slot-photo', slotId='legacy-slot')
    cases = [
        ('photo-sticker-text', mixed), ('ai-cutout', removed),
        ('transparent-png', {'objects': [mixed['objects'][0]]}),
        ('legacy-template', legacy), ('editable-text', fx.fx.draft),
        ('multilayer-template', fx.design()), ('not-received', mixed),
    ]
    server = make_server('127.0.0.1', 0, app.app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with mock.patch.object(app.print_center, 'wake_dispatcher'), \
             mock.patch('editable_stickers.public_image', return_value=fixture.fixture.mask()), \
             sync_playwright() as playwright:
            engine = os.environ.get('BROWSER_ENGINE', 'webkit')
            browser = getattr(playwright, engine).launch()
            try:
                for name, design in cases:
                    context = browser.new_context(viewport={'width': 390, 'height': 844},
                                                  has_touch=True, is_mobile=True)
                    page = context.new_page()
                    is_large = name == 'transparent-png'
                    if is_large:
                        page.route('**/fixture-720.png', lambda route: route.fulfill(
                            body=large.getvalue(), content_type='image/png'))
                    requests, responses, status_checks = [], [], []
                    preparation = []
                    page.on('response', lambda response: preparation.append(response.status)
                            if response.url.endswith('/api/checkout-preparation') and response.request.method == 'POST'
                            else None)
                    lose_first = name == 'editable-text'
                    not_received = name == 'not-received'

                    def checkout(route):
                        requests.append(route.request.post_data_json)
                        if not_received and len(requests) == 1:
                            route.abort('failed')
                            return
                        response = route.fetch()
                        responses.append(response.json())
                        assert response.status == 200, (name, response.status, response.text())
                        if lose_first and len(requests) == 1:
                            route.abort('failed')
                        else:
                            route.fulfill(response=response)

                    page.route('**/api/create_order', checkout)
                    def status_check(route):
                        status_checks.append(route.request.post_data_json['idempotency_key'])
                        route.continue_()
                    page.route('**/api/order_request_status', status_check)
                    before = app.commerce.read()
                    try:
                        # initializeFront restores IndexedDB cart before its health probe.
                        # Seed the isolated cart only after that real boot lifecycle finishes.
                        with page.expect_response(lambda r: r.url == origin + '/api/health'):
                            page.goto(origin + '/', wait_until='domcontentloaded')
                        page.wait_for_function("() => !!window.BenfuwanOrderPayload && !!window.BenfuwanMultilayerFront && typeof shopData!=='undefined' && shopData.models?.length")
                        page.evaluate('''async data => {
                          if(data.design.layer_contract_version==='multilayer-v1'){
                            const r=await fetch('/api/template_contract/multilayer-fixture?model_id='+encodeURIComponent(data.model)+'&style_id='+encodeURIComponent(data.style));
                            const contract=await r.json();if(!r.ok)throw Error(contract.msg);
                            data.design.templateBinding=contract.binding;
                            for(const item of data.design.objects){item.templateApplicationId=contract.binding.applicationId;item.layerInstanceId=contract.binding.applicationId+':'+item.layerId;}
                          }
                          let production=data.artwork;
                          if(data.large){
                            const blob=await (await fetch('/fixture-720.png')).blob();
                            production=await new Promise((resolve,reject)=>{
                              const r=new FileReader();r.onload=()=>resolve(r.result);r.onerror=reject;r.readAsDataURL(blob);
                            });
                          }
                          cartItem={modelId:data.model,styleId:data.style,modelName:'測試型號',styleName:'測試殼款',colorName:'透明',quantity:1,payment:'現金',price:390,
                            printBase64:production,mockupBase64:data.artwork,designJson:data.design,
                            productionMeta:{ppm:BenfuwanProductionHQ.PPM,dpi:720,width:2030,height:4241}};
                          if(data.keepSource){
                            cartItem.draftKey='protected-source:lost-response';cartItem.draftRevision='source-revision';
                            await idbSet(cartItem.draftKey,{revision:'source-revision',design:data.design});
                          }
                          await idbSet('cart',cartItem);goCheckoutFromCart();
                        }''', dict(model=fx.model, style=fx.style, artwork=artwork, design=design, keepSource=lose_first, large=is_large))
                        page.locator('#form-surname').fill('回歸')
                        if name == 'photo-sticker-text':
                            if not preparation:
                                with page.expect_response(lambda r: r.url.endswith('/api/checkout-preparation') and r.request.method == 'POST'):
                                    page.evaluate("() => renderCart()")
                            assert app.commerce.read()['order_finance'] == before['order_finance']
                            assert not requests
                        feedback = page.locator('#submit-order').evaluate('''button => {
                          button.click();
                          return [button.disabled, button.getAttribute('aria-busy'),
                            document.getElementById('busy-overlay').classList.contains('show'),
                            document.getElementById('page-success').classList.contains('active')];
                        }''')
                        assert feedback == [True, 'true', True, False], (name, feedback)
                        if lose_first or not_received:
                            page.wait_for_function("() => document.getElementById('toast').textContent.includes('送單失敗') && !document.getElementById('submit-order').disabled")
                            with page.expect_response(lambda r: r.url == origin + '/api/health'):
                                page.reload(wait_until='domcontentloaded')
                            page.wait_for_function("() => !!window.BenfuwanMultilayerFront && typeof cartItem!=='undefined' && cartItem?.orderKey")
                            page.evaluate('() => goCheckoutFromCart()')
                            page.locator('#form-surname').fill('回歸')
                            page.locator('#submit-order').click()
                        page.wait_for_function("() => document.getElementById('page-success').classList.contains('active')")
                        order_id = page.locator('#success-id').inner_text()
                        assert len(requests) == (2 if not_received else 1), (name, len(requests))
                        assert preparation == [200], (name, preparation)
                        assert all('prepared_checkout' in body and 'print_file' not in body and 'design_json' not in body
                                   for body in requests), name
                        if lose_first:
                            assert status_checks == [requests[0]['idempotency_key']]
                            assert responses[0]['order_id'] == order_id
                            assert page.evaluate("async () => (await idbGet('protected-source:lost-response')).revision") == 'source-revision'
                        elif not_received:
                            assert status_checks == [requests[0]['idempotency_key']]
                            assert requests[0]['idempotency_key'] == requests[1]['idempotency_key']
                        else:
                            assert status_checks == [], (name, status_checks)
                        after = app.commerce.read()
                        assert len(after['order_finance']) == len(before['order_finance']) + 1
                        sku_id = after['order_finance'][order_id]['sku_id']
                        old_sku = next(s for s in before['skus'] if s['id'] == sku_id)
                        new_sku = next(s for s in after['skus'] if s['id'] == sku_id)
                        assert new_sku['stock_qty'] == old_sku['stock_qty'] - 1
                        assert len([r for r in after['inventory_ledger'] if r['order_id'] == order_id]) == 1
                        order = app.commerce.store.order(order_id)
                        with app.print_center.store.connection() as db:
                            handoff = db.execute("""select marker_version,state from print_handoffs
                                where order_id=?""", (order_id,)).fetchone()
                        assert tuple(handoff) == ('auto-print-handoff-v1', 'PENDING'), handoff
                        for key in ('print_path', 'mockup_path'):
                            if is_large:
                                expected = large if key == 'print_path' else raw
                                assert (Path(app.SAVE_DIR) / order[key]).read_bytes() == expected.getvalue()
                            with Image.open(Path(app.SAVE_DIR) / order[key]) as saved:
                                assert saved.size == (2030, 4241)
                                assert abs(saved.info['dpi'][0] - 720) < .1
                        orders = fx.client.get('/api/admin/get_orders', query_string={'order_id': order_id}).json
                        assert any(r.get('order_id', r.get('id')) == order_id for r in orders['data'])
                        assert page.evaluate("() => idbGet('cart')") is None
                        assert fx.fx.fixture.fake.calls == []
                        print('CHECKOUT_PROTECTED_OK', engine, name, 'one order / one deduction / no vendor', flush=True)
                    finally:
                        context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        worker.join(timeout=5)
        fx.doCleanups()


if __name__ == '__main__':
    run()
