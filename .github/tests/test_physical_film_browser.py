"""Real storefront, isolated order, canonical renderer and fake device."""
import base64
import copy
import io
import json
import os
from pathlib import Path
import sys
import threading
from unittest import mock

from PIL import Image, ImageChops, ImageDraw, ImageFilter
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
import test_editable_stickers as fixture
from admin_perf_patch import install as install_admin
from remanufacture_orders import identity
from physical_film import frame_for, profile_for_dispatch

APP = fixture.app
W, H, X, Y, B = 61.5, 37.5, 71, 30, .3
DENSITY = 40
PAGE = (64, 40)
NOMINAL_ORIGIN = (1.15, 1.30)
PREVIEW_ORIGIN = (1.05, 1.20)
PREVIEW = '/static/physical-film-preview-fixture.png'
PRINT = '/static/physical-film-print-fixture.png'
HOLES = [(11, 10, 14), (11, 27, 14), (28, 18.5, 14), (53, 8, 6.5),
         (53, 18.5, 1), (53, 29, 6.5)]
MARK = (35.2, 8.7)
VENDOR = '/api/Device/receiveTask'


def png(image, dpi=720):
    out = io.BytesIO()
    image.save(out, 'PNG', dpi=(dpi, dpi))
    return out.getvalue()


def mask(bleed, preview=False, original_hole=False):
    width, height = [round(length * DENSITY) for length in PAGE]
    alpha = Image.new('L', (width, height))
    draw = ImageDraw.Draw(alpha)
    ox, oy = PREVIEW_ORIGIN if preview else NOMINAL_ORIGIN
    left, top = round((ox-bleed)*DENSITY), round((oy-bleed)*DENSITY)
    right, bottom = round((ox+W+bleed)*DENSITY)-1, round((oy+H+bleed)*DENSITY)-1
    draw.rounded_rectangle((left, top, right, bottom), radius=round((4 + bleed) * DENSITY), fill=255)
    for idx, (x, y, diameter) in enumerate(HOLES):
        if (preview and idx > 2) or (original_hole and idx == 3):
            diameter += .6
        cx, cy = (x + ox) * DENSITY, (y + oy) * DENSITY
        r = diameter * DENSITY / 2
        draw.ellipse((round(cx-r), round(cy-r), round(cx+r)-1, round(cy+r)-1), fill=0)
    bitmap = Image.new('RGBA', alpha.size, 'white')
    bitmap.putalpha(alpha)
    return png(bitmap, round(DENSITY * 25.4))


def check_manual_rotation(cfg):
    profile = dict(width_mm=W, height_mm=H, left_mm=X, top_mm=Y, angle=12)
    tilted = {**cfg, 'print_angle':12, 'film_bleed_mm':0}
    assert profile_for_dispatch(profile, frame_for(tilted))==profile
    tilted['film_bleed_mm']=B
    try:
        frame_for(tilted)
    except ValueError as error:
        assert '校正後的瑞印' in str(error)
    else:
        raise AssertionError('rotated bleed accepted without verified task origin')
    job = profile_for_dispatch(profile,frame_for({**tilted,'film_rotated_xy':[70.6,29.8]}))
    assert [job[k] for k in ('width_mm','height_mm','left_mm','top_mm','angle')]==[62.1,38.1,70.6,29.8,12]


def decode(url):
    return base64.b64decode(url.split(',', 1)[1])


def image(raw):
    return Image.open(io.BytesIO(raw)).convert('RGBA')


def physical_size(img, bleed):
    return ((W + 2 * bleed) / img.width, (H + 2 * bleed) / img.height)


def hole(img, x, y, bleed, output_mm=None):
    dx, dy = (output_mm[0]/img.width, output_mm[1]/img.height) if output_mm else physical_size(img, bleed)
    p = img.getchannel('A')
    ix, iy = round((x + bleed) / dx - .5), round((y + bleed) / dy - .5)

    def limits(pos, size, get):
        assert get(pos) < 128, (x, y, pos, get(pos))
        a = b = pos
        while a and get(a - 1) < 128:
            a -= 1
        while b + 1 < size and get(b + 1) < 128:
            b += 1
        return a, b

    l, r = limits(ix, img.width, lambda i: p.getpixel((i, iy)))
    t, b = limits(iy, img.height, lambda i: p.getpixel((ix, i)))
    return ((r - l + 1) * dx, (b - t + 1) * dy, (l + r + 1) * dx / 2 - bleed, (t + b + 1) * dy / 2 - bleed)


def inspect_geometry(bitmap, bleed):
    actual = [hole(bitmap, x, y, bleed) for x, y, _ in HOLES]
    for (w, h, x, y), (expected_x, expected_y, diameter) in zip(actual, HOLES):
        assert abs(w-diameter) < .07 and abs(h-diameter) < .07, (w, h, diameter)
        assert abs(x-expected_x) < .055 and abs(y-expected_y) < .055, (x,y,expected_x,expected_y)
    if bleed:
        a = bitmap.getchannel('A')
        for x,y in [(0,bitmap.height//2),(bitmap.width-1,bitmap.height//2),
                    (bitmap.width//2,0),(bitmap.width//2,bitmap.height-1)]:
            assert a.getpixel((x,y)) >= 128
        assert tuple(round((specified - nominal)/2, 2) for specified, nominal in
                     zip((62.1,38.1),(W,H))) == (B,B)
    return actual


def landmark(bitmap, bleed):
    dx, dy = physical_size(bitmap, bleed)
    ix, iy = int((MARK[0] + bleed) / dx), int((MARK[1] + bleed) / dy)
    p = bitmap.load()
    original = p[ix, iy]
    assert original[:3] == (34, 171, 91), original
    xs = [x for x in range(ix-75, ix+75) if p[x,iy][:3] == original[:3] and p[x,iy][3] == 255]
    ys = [y for y in range(iy-75, iy+75) if p[ix,y][:3] == original[:3] and p[ix,y][3] == 255]
    return ((min(xs)+max(xs)+1)*dx/2-bleed, (min(ys)+max(ys)+1)*dy/2-bleed,
            len(xs)*dx,len(ys)*dy)


def contrast_artifacts(path, old, preview, final_png, zero_png):
    path.mkdir(parents=True, exist_ok=True)
    for name, bitmap in [('legacy-production', old), ('actual-shape-preview', preview),
                         ('fixed-720-production', final_png), ('fixed-no-bleed', zero_png)]:
        (path/(name+'.png')).write_bytes(png(bitmap))
    # Align every panel to the nominal datum inside the larger production
    # frame. Green marks added coverage and red marks removed coverage.
    def registered(img):
        x, y = round(B * final_png.width/(W + 2 * B)), round(B * final_png.height/(H + 2 * B))
        out = Image.new('RGBA', final_png.size)
        nominal_size = (round(W * final_png.width/(W + 2 * B)), round(H * final_png.height/(H + 2 * B)))
        out.paste(img.resize(nominal_size, Image.Resampling.BILINEAR), (x,y))
        return out
    mask_old = registered(old).getchannel('A').point(lambda v:255 if v >= 128 else 0)
    mask_new = final_png.getchannel('A').point(lambda v:255 if v >= 128 else 0)
    added, removed = ImageChops.subtract(mask_new, mask_old), ImageChops.subtract(mask_old, mask_new)
    diff = Image.new('RGBA', final_png.size,(254,254,254,0))
    for layer, tone in [(added,(25,160,94)),(removed,(214,56,54))]:
        fill=Image.new('RGBA',final_png.size,tone+(255,))
        diff.paste(fill,mask=layer)
    diff.save(path/'aligned-pixel-difference.png')
    overlay = final_png.copy()
    old_edge = ImageChops.subtract(mask_old.filter(ImageFilter.MaxFilter(3)), mask_old)
    overlay.paste(Image.new('RGBA',overlay.size,(29,58,204,255)),mask=old_edge)
    overlay.save(path/'aligned-old-outline-new-production.png')
    return {'addedPixels':added.histogram()[255],'removedPixels':removed.histogram()[255]}


def only_flash_changed(before, after):
    diff = ImageChops.difference(before, after)
    changed = diff.getchannel('A')
    for band in ('R','G','B'):
        changed=ImageChops.lighter(changed,diff.getchannel(band))
    x,y,_ = HOLES[3]
    dx,dy = physical_size(after,B)
    limit = (int((x+B-3.7)/dx), int((y+B-3.7)/dy), int((x+B+3.7)/dx)+1, int((y+B+3.7)/dy)+1)
    bbox = changed.getbbox()
    assert bbox and bbox[0]>=limit[0] and bbox[1]>=limit[1] and bbox[2]<=limit[2] and bbox[3]<=limit[3],bbox
    return changed.point(lambda value:255 if value else 0)


def run():
    install_admin(APP)
    fx = fixture.EditableTests()
    fx.setUp()
    fixtures = {PREVIEW: mask(0, preview=True), PRINT: mask(B)}
    original_static = APP.app.view_functions['static']

    def load_image(app, url):
        return fixtures[url]

    def serve(filename):
        return (APP.app.response_class(fixtures['/static/'+filename], mimetype='image/png')
                if '/static/'+filename in fixtures else original_static(filename=filename))

    engine = os.environ.get('BROWSER_ENGINE','webkit')
    destination = Path(os.environ.get('FILM_AUDIT_DIR', str(ROOT/'__pycache__'/'film-audit'))) / engine
    server = make_server('127.0.0.1',0,APP.app,threaded=True)
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw, mock.patch.object(fixture.editable,'public_image',side_effect=load_image), \
                mock.patch.dict(APP.app.view_functions,{'static':serve}), mock.patch.object(APP.print_center,'wake_dispatcher'), \
                mock.patch.dict(os.environ,{'ORDER_REMAKE_ENABLED':'true','ORDER_PIXEL_REPRINT_ENABLED':'true'}):
            browser = getattr(pw,engine).launch()
            try:
                reports=[]
                for model_name in ('iPhone 17 Pro', 'iPhone 18 Pro'):
                    current = fx.client.get('/api/shop_data').json
                    shop = copy.deepcopy(current['data'])
                    model, style = shop['models'][0], shop['styles'][0]
                    model.update(name=model_name, product_type='camera_film', direct_style_id=fx.style)
                    style.update(product_type='camera_film', colors=[], model_colors={})
                    cfg = dict(preview_mask_img=PREVIEW, print_line_img=PRINT, print_w=W, print_h=H,
                               print_x=X, print_y=Y, print_angle=0, film_bleed_mm=B,
                               film_origins_mm={'preview':list(PREVIEW_ORIGIN),'production':list(NOMINAL_ORIGIN)})
                    model['case_profiles']={fx.style:cfg}
                    body={'shop_data':shop,'model_id':fx.model,'style_id':fx.style,'expected_version':current['version']}
                    if not reports:
                        check_manual_rotation(cfg)
                        # Reproduce the former 64 x 40 W/H workaround. Reject it
                        # while allowing a registered 64 x 40 source page below.
                        bad=copy.deepcopy(body)
                        bad['shop_data']['models'][0]['case_profiles'][fx.style].update(print_w=64,print_h=40)
                        response=fx.client.post('/api/admin/print/model-profiles',json=bad)
                        assert response.status_code==400,response.json
                        bad=copy.deepcopy(body)
                        bad['shop_data']['models'][0]['case_profiles'][fx.style].pop('film_origins_mm')
                        response=fx.client.post('/api/admin/print/model-profiles',json=bad)
                        assert response.status_code==400,response.json
                        bad=copy.deepcopy(body)
                        bad['shop_data']['models'][0]['case_profiles'][fx.style]['film_origins_mm']['production'][0]+=.5
                        response=fx.client.post('/api/admin/print/model-profiles',json=bad)
                        assert response.status_code==400,response.json
                    response=fx.client.post('/api/admin/print/model-profiles',json=body)
                    assert response.status_code==200,response.json
                    profiles=fx.client.get('/api/shop_data').json['data']['models'][0]['case_profiles']
                    saved_profile=profiles[fx.style]
                    assert [saved_profile[k] for k in ('print_w','print_h','print_x','print_y','print_angle')]==[W,H,X,Y,0]
                    assert [saved_profile['film_pages']['production'][k] for k in ('width','height')]==list(PAGE)
                    context=browser.new_context(viewport={'width':390,'height':844},has_touch=True,is_mobile=True)
                    page=context.new_page()
                    page.route('https://cdnjs.cloudflare.com/ajax/libs/fabric.js/**',lambda route:route.fulfill(
                        path=str(ROOT/'static/vendor/fabric-5.3.1.min.js'),content_type='text/javascript'))
                    page.goto(origin,wait_until='domcontentloaded')
                    keyboard=page.locator('#form-surname')
                    page.wait_for_function("() => window.BenfuwanOrderPayload && shopData.models[0]?.case_profiles")
                    payload=page.evaluate("""async ({base,flash,x,y})=>{
                        const model=shopData.models[0],style=shopData.styles[0];
                        selectModel(model);selectStyle(style);await startEditor(false);
                        const f=ctx.filmFrame, h=canvas.height/f.height,w=canvas.width/f.width;
                        setCanvasBackground('#ce5182');
                        const landmark=new fabric.Rect({left:(x-1.6)*w,top:(y-1.1)*h,width:3.2*w,height:2.2*h,
                           fill:'#22ab5b',strokeWidth:0,objectCaching:false});
                        canvas.add(landmark);recordHistory(true);
                        const mask=await BenfuwanPrintMask.loadImage(ctx.printLineUrl,'mask');
                        const normalized=BenfuwanPrintMask.normalizeMaskImage(mask);
                        const legacy=BenfuwanPrintMask.renderPrint(canvas,normalized,1743,1063);
                        const oldPageAsPrint=BenfuwanPrintMask.renderPrint(canvas,normalized,1814,1134);
                        const zeroMask=await BenfuwanPrintMask.loadImage(base,'zero mask');
                        const zero=BenfuwanPrintMask.renderPhysicalFilm(canvas,zeroMask,1743,1063,{...f,bleed:0});
                        const flashMask=await BenfuwanPrintMask.loadImage(flash,'single hole baseline mask');
                        const prior=BenfuwanPrintMask.renderPhysicalFilm(canvas,flashMask,1760,1080,f);
                        const before={legacy:legacy.toDataURL(), wrong:oldPageAsPrint.toDataURL(),
                                      zero:zero.toDataURL(), flash:prior.toDataURL()};
                        legacy.width=oldPageAsPrint.width=zero.width=prior.width=normalized.canvas.width=1;
                        legacy.height=oldPageAsPrint.height=zero.height=prior.height=normalized.canvas.height=1;
                        await openPreview();await BenfuwanProductionHQ.whenReady(ctx);
                        return {...before, print:ctx.printBase64, preview:ctx.mockupBase64,
                          meta:ctx.productionMeta, pos:[landmark.left,landmark.top,landmark.width,landmark.height]};
                    }""",{'base':'data:image/png;base64,'+base64.b64encode(mask(0)).decode(),
                          'flash':'data:image/png;base64,'+base64.b64encode(mask(B,original_hole=True)).decode(),
                          'x':MARK[0],'y':MARK[1]})
                    assert payload['meta']['dpi']==720,payload['meta']
                    assert (payload['meta']['width'],payload['meta']['height'])==(1760,1080)
                    preview=image(decode(payload['preview']))
                    assert preview.width==1200 and abs(preview.width/preview.height-W/H)<.003
                    for x,y,diameter in HOLES[3:]:
                        assert abs(hole(preview,x,y,0)[0]-(diameter+.6))<.1
                    front=image(decode(payload['print']))
                    baseline=image(decode(payload['zero']))
                    legacy_wrong=image(decode(payload['wrong']))
                    flash_x,flash_y,_=HOLES[3]
                    old_x,old_y=(flash_x+B)*PAGE[0]/(W+2*B),(flash_y+B)*PAGE[1]/(H+2*B)
                    legacy_flash=hole(legacy_wrong,old_x,old_y,0,output_mm=PAGE)
                    assert abs(legacy_flash[2]-flash_x)>1.5
                    only_flash_changed(image(decode(payload['flash'])),front)
                    inspect_geometry(front,B)
                    assert all(abs(a-b)<.07 for a,b in zip(landmark(front,B),landmark(baseline,0)))
                    assert all(abs(a-b)<.07 for a,b in zip(landmark(front,B)[:2],MARK))
                    page.evaluate('async()=>{await confirmDesignToCart();await goCheckoutFromCart()}')
                    page.wait_for_function("() => document.querySelector('#page-checkout.active')")
                    keyboard.fill('隔離')
                    page.locator('#submit-order').click()
                    page.wait_for_function("() => document.querySelector('#page-success.active')")
                    order_id=page.locator('#success-id').inner_text()
                    order=APP.commerce.store.order(order_id)
                    doc=order['design_json']
                    assert doc['production']['filmFrame']==payload['meta']['filmFrame']
                    # The exact storefront art and specimen-only preview are kept separately.
                    assert APP.print_center._download_artwork(order['print_path'])==decode(payload['print'])
                    assert APP.print_center._download_artwork(order['mockup_path'])==decode(payload['preview'])
                    calls_before=len([1 for p,_ in fx.fixture.fake.calls if p==VENDOR])
                    fx.fixture.fake.responses[VENDOR]={'code':0,'data':{'taskid':'film-test-'+model_name}}
                    APP.print_center.dispatch_auto_once()
                    APP.print_center.dispatch_auto_once()
                    calls=[payload for path,payload in fx.fixture.fake.calls if path==VENDOR]
                    assert len(calls)==calls_before+1,calls
                    send=calls[-1]
                    assert [float(send[k]) for k in ('width','height','left','top','angle')]==[62.1,38.1,70.7,29.7,0]
                    assert send['channel']=='1' and 'spot_color' not in send
                    job=APP.print_center.store.latest_job(order_id)
                    assert job['state']=='QUEUED' and job['vendor_taskid']=='film-test-'+model_name
                    raw=APP.print_center._download_artwork(job['artwork_path'])
                    expected=Image.open(io.BytesIO(raw))
                    assert expected.size==(1760,1080) and abs(expected.info['dpi'][0]-720)<.05
                    canonical=image(raw)
                    archived_mask=doc['production']['maskPath']
                    def material(path):
                        return mask(B,original_hole=True) if path==archived_mask else APP.print_center._download_artwork(path)
                    _, same_design_prior_hole, _ = fixture.editable.render(
                        APP, order, {'width_mm':W,'height_mm':H}, material)
                    single_hole = only_flash_changed(image(same_design_prior_hole),canonical)
                    assert all(abs(a-b)<.07 for a,b in zip(landmark(front,B),landmark(canonical,B)))
                    front_alpha = front.getchannel('A').point(lambda v:255 if v>=128 else 0)
                    print_alpha = canonical.getchannel('A').point(lambda v:255 if v>=128 else 0)
                    alpha_delta = ImageChops.difference(front_alpha, print_alpha).histogram()[255]
                    assert alpha_delta < canonical.width*canonical.height*.002,alpha_delta
                    assert not any(path.endswith(('startPrint','pushPrint')) for path,_ in fx.fixture.fake.calls)
                    measured=inspect_geometry(canonical,B)
                    assert all(abs(a-b)<.09 for main,same in zip(measured[:3],inspect_geometry(baseline,0)[:3])
                               for a,b in zip(main,same))
                    location={'x':70.7+landmark(canonical,B)[0]+B,'y':29.7+landmark(canonical,B)[1]+B}
                    assert abs(location['x']-(X+MARK[0]))<.07 and abs(location['y']-(Y+MARK[1]))<.07
                    from hashlib import sha256
                    assert sha256(raw).hexdigest()==job['artwork_sha256']
                    out=destination/model_name.replace(' ','-')
                    difference=contrast_artifacts(out,image(decode(payload['legacy'])),preview,canonical,baseline)
                    single_hole.save(out/'single-hole-difference.png')
                    (out/'legacy-page-as-print.png').write_bytes(png(legacy_wrong))
                    signed_path=send['file'].split('https://print.fixture.invalid',1)[-1]
                    delivery=fx.client.get(signed_path)
                    assert delivery.status_code==200 and delivery.data==raw
                    # Restore from the archived frame without using a current product setting.
                    context.close()
                    admin=browser.new_context()
                    admin.add_cookies([{'name':c.key,'value':c.value,'url':origin} for c in fx.client._cookies.values()])
                    ap=admin.new_page()
                    # Capture source selection even when the final crop is a canvas.
                    def trace_reedit_clip(route):
                        probe="""window.__filmClipSources=[];
                        const testMask=window.BenfuwanPrintMask;
                        window.BenfuwanPrintMask={...testMask,ensureClip(...args){
                          window.__filmClipSources.push(new URL(args[1],location.href).pathname);
                          return testMask.ensureClip(...args);
                        }};
                        """
                        script=(ROOT/'static/front-order-design-v1.js').read_text(encoding='utf-8')
                        route.fulfill(status=200,content_type='text/javascript',body=probe+script)
                    ap.route('**/static/front-order-design-v1.js?*',trace_reedit_clip)
                    ap.goto(origin+'/admin/order-design/'+order_id,wait_until='domcontentloaded')
                    ap.locator('#order-design-save:enabled').wait_for(timeout=20000)
                    assert ap.evaluate("() => ctx.filmFrame.bleed===.3 && !!document.querySelector('#print-area-guide')?.naturalWidth")
                    # The die-line can be visible even when the actual artwork is blank.
                    # Verify that this restored canvas uses the production alpha and
                    # already paints the archived landmark before an edit or save.
                    restored_pixel_probe="""() => {
                        const clip=canvas.clipPath;
                        const landmark=canvas.getObjects().find(o=>o.type==='rect' && o.fill==='#22ab5b');
                        if(!clip || !landmark) return null;
                        const center=fabric.util.transformPoint(landmark.getCenterPoint(),canvas.viewportTransform);
                        const retina=canvas.getRetinaScaling(),el=canvas.lowerCanvasEl;
                        canvas.renderAll();
                        return {clips:window.__filmClipSources,
                                print:new URL(ctx.printLineUrl,location.href).pathname,
                                preview:new URL(ctx.maskUrl,location.href).pathname,
                                rgba:Array.from(el.getContext('2d').getImageData(
                                  Math.round(center.x*retina),Math.round(center.y*retina),1,1).data)};
                    }"""
                    restored_pixel=ap.evaluate(restored_pixel_probe)
                    assert restored_pixel['print'] != restored_pixel['preview'], restored_pixel
                    assert len(restored_pixel['clips'])>=2 and set(restored_pixel['clips'])=={restored_pixel['preview']}, restored_pixel
                    assert restored_pixel['rgba'] == [34,171,91,255], restored_pixel

                    # Exercise the Edge variant with the same archived objects but
                    # distinct preview/print sources. Only the fixture transport
                    # is adjusted; the backend and original order aren't edited.
                    edge=admin.new_page()
                    edge.route('**/static/front-order-design-v1.js?*',trace_reedit_clip)
                    def edge_open(route):
                        upstream=route.fetch()
                        payload=upstream.json()
                        frame=payload['design']['production']['filmFrame']
                        frame['version']='physical-film-edge-v1'
                        frame.pop('sources',None)
                        route.fulfill(response=upstream,json=payload)
                    edge.route('**/api/admin/order-design/*/open',edge_open)
                    edge.goto(origin+'/admin/order-design/'+order_id,wait_until='domcontentloaded')
                    edge.locator('#order-design-save:enabled').wait_for(timeout=20000)
                    sample=edge.evaluate(restored_pixel_probe)
                    assert sample is not None, 'archived landmark or active mask missing'
                    assert sample['print'] != sample['preview'], sample
                    assert len(sample['clips'])>=2 and set(sample['clips'])=={sample['print']}, sample
                    assert sample['rgba']==[34,171,91,255], sample
                    edge.close()
                    ap.evaluate("() => {setCanvasBackground('#ce5183');recordHistory(true);closeSheets();}")
                    with ap.expect_response(lambda response:response.url.endswith('/save')) as pending:
                        ap.locator('#order-design-save').click()
                    saved=pending.value.json()
                    ap.wait_for_function("() => document.querySelector('#order-design-status')?.textContent.includes('V2 草稿已保存')")
                    archived=APP.order_designs.rows(order_id)[-1]['document']
                    assert archived['production']['filmFrame']==doc['production']['filmFrame']
                    assert tuple(archived['revisionPrint']['size'])==(1760,1080) and float(archived['revisionPrint']['profile']['left_mm'])==70.7
                    assert APP.commerce.store.order(order_id)==order

                    fx.fixture.fake.responses[VENDOR]={'code':0,'data':{'taskid':'remake-'+model_name}}
                    with ap.expect_response(lambda response:response.url.endswith('/revision/finish')) as pending:
                        ap.locator('#page-editor .done').click()
                    assert pending.value.status==200
                    child=identity(order_id,saved['version'],saved['hash'])
                    remake=APP.commerce.store.order(child)
                    assert child.startswith('MK-') and (remake['remake_source_id'],remake['total'])==(order_id,0)
                    retry=fx.client.post(f'/api/admin/order-design/{order_id}/revision/finish',
                        headers={'X-Order-Design':'1'},json={k:saved[k] for k in ('version','hash')})
                    assert retry.json.get('orderId')==child,retry.json
                    remake_calls=[item for path,item in fx.fixture.fake.calls if path==VENDOR]
                    assert len(remake_calls)==calls_before+2
                    assert all(remake_calls[-1][k]==send[k] for k in ('width','height','left','top','angle'))
                    ap.wait_for_url(origin+'/admin')
                    ap.wait_for_function('() => Boolean(window.BenfuwanModelProfilesAdmin)')
                    ap.evaluate('async ([model,style]) => {await loadShop(true);openModelEditor(model,style)}',[fx.model,fx.style])
                    for field, expected in (('w',W),('h',H),('x',X),('y',Y),('angle',0)):
                        control=ap.locator('#model-profile-'+field)
                        assert control.is_editable() and float(control.input_value())==expected
                    assert '64.00 × 40.00 mm' in ap.locator('.bf-profile-panel').inner_text()
                    ap.goto(origin+'/admin/order-design/'+child,wait_until='domcontentloaded')
                    ap.locator('#order-design-save:enabled').wait_for(timeout=20000)
                    assert ap.evaluate("() => ctx.filmFrame.bleed===.3 && new fabric.Color(canvas.backgroundColor).toHex()==='CE5183'")
                    admin.close()
                    report={'model':model_name,'browser':engine,'sizePx':[1760,1080],'previewPx':list(preview.size),
                            'sourcePageMm':PAGE,'sourceNominalOriginMm':NOMINAL_ORIGIN,
                            'previewSourceNominalOriginMm':PREVIEW_ORIGIN,
                            'legacyPageAsPrintFlashDiameterAndCenter':legacy_flash,
                            'singleHoleDifferencePixels':single_hole.histogram()[255],'differencesOutsideSingleHole':0,
                            'outputMm':[62.1,38.1],'receiveTaskXY':[70.7,29.7],'holeDiametersAndCenters':measured,
                            'landmarkDeviceMm':location,'newAlphaDifference':difference,
                            'frontendRgbaMatchesServer':front.tobytes()==canonical.tobytes(),
                            'frontendAlphaThresholdDifferencePixels':alpha_delta,'rasterDeliveryEqualsServer':True,
                            'remakeUsesFrozenFrameAndDeduplicates':True}
                    (out/'measurements.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
                    reports.append(report)
                    print('PHYSICAL_FILM_OK',json.dumps(report),flush=True)
            finally:
                browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        fx.doCleanups()


if __name__=='__main__':
    run()
