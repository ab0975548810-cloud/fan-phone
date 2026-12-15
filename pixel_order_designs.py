"""Native-pixel repairs: immutable base, explicit edits, no catalog geometry."""
import base64
import json
import copy
import hashlib
import io
import math
import os
import re
import uuid
import threading
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageChops, ImageCms, ImageColor, ImageMath, PngImagePlugin
import struct
from flask import request, send_file
from pixel_extraction import select_component, select_rectangle, select_polygon, preview as lightweight_preview
from design_sources import read
from editable_stickers import image_bytes, nodes, validate
from order_designs import digest, persist_asset

TILE_EDGE=1024
FIELDS=('sku_id','width_mm','height_mm','left_mm','top_mm','angle','copies','channel','spot_color')
_PIXEL_SLOT=threading.BoundedSemaphore(1)


def sha(raw):return hashlib.sha256(raw).hexdigest()


def png(raw, size=None, dpi=False):
    image_bytes(raw)
    im=Image.open(io.BytesIO(raw))
    if im.format!='PNG' or im.width*im.height>18000000:raise ValueError('只接受安全尺寸的原生產 PNG')
    if raw[24]>8:raise ValueError('原圖超過 8 位元色深，禁止自動降色深修補')
    if im.mode not in ('RGB','RGBA','P','L','LA'):raise ValueError('原圖色彩位深需先核對，禁止自動轉換')
    if im.info.get('icc_profile'):
        if len(im.info['icc_profile'])>4000000:raise ValueError('ICC 設定容量無效')
        ImageCms.ImageCmsProfile(io.BytesIO(im.info['icc_profile']))
    if size and im.size!=tuple(size):raise ValueError('修補圖尺寸不符，禁止縮放原圖')
    if dpi and any(abs(n-720)>.1 for n in im.info.get('dpi',(0,0))):raise ValueError('原生產圖缺少可驗證的 720 DPI，禁止推測尺寸')
    return im.convert('RGBA')


def decode(value):
    if not isinstance(value,str) or not value.startswith('data:image/png;base64,') or len(value)>70000000:raise ValueError('修補圖格式或容量無效')
    return base64.b64decode(value.split(',',1)[1],validate=True)


def compose(raw, overlay_raw, erase_raw, allow_draft_expansion=False, backdrop=None, print_alpha=None):
    if not _PIXEL_SLOT.acquire(timeout=5):raise ValueError('像素驗證忙碌，請稍後重試；原圖未變更')
    try:return _compose(raw,overlay_raw,erase_raw,allow_draft_expansion,backdrop,print_alpha)
    finally:_PIXEL_SLOT.release()


def upload_png(files, name):
    file = files.get(name)
    if file is None:
        raise ValueError('缺少修補圖')
    content = file.read(52_500_001)
    if len(content) > 52_500_000:
        raise ValueError('修補圖容量過大')
    return content


def tiled_layer(files, name, size):
    if isinstance(files, bytes):
        return png(files, size)
    width, height = size
    layer = Image.new('RGBA', size)
    profile = None
    for y in range(0, height, TILE_EDGE):
        for x in range(0, width, TILE_EDGE):
            tile = png(upload_png(files, f'{name}-{x}-{y}'),
                       (min(TILE_EDGE, width-x), min(TILE_EDGE, height-y)))
            tile_profile = tile.info.get('icc_profile')
            if x == y == 0:
                profile = tile_profile
            if tile_profile != profile:
                raise ValueError('修補圖片色彩設定不一致')
            layer.paste(tile, (x, y))
    if profile:
        layer.info['icc_profile'] = profile
    return layer


def outside_print_mask(alpha, mask):
    return ImageChops.multiply(alpha,mask.point(lambda n:0 if n else 255)).getbbox()


def mapped_alpha(alpha, mask, bounds, operation):
    """Apply edge arithmetic in bounded tiles; never resample the V1 raster."""
    if not bounds:
        return alpha
    left,top,right,bottom=bounds
    for y in range(top,bottom,TILE_EDGE):
        for x in range(left,right,TILE_EDGE):
            box=(x,y,min(right,x+TILE_EDGE),min(bottom,y+TILE_EDGE))
            band=mask.crop(box)
            if band.getextrema()!=(255,255):
                alpha.paste(ImageMath.lambda_eval(operation,a=alpha.crop(box),m=band),(x,y))
    return alpha


def _compose(raw, overlay_raw, erase_raw, allow_draft_expansion=False, backdrop=None, print_alpha=None):
    base = png(raw, dpi=True)
    overlay = tiled_layer(overlay_raw, 'overlay', base.size)
    erase = tiled_layer(erase_raw, 'erase', base.size)
    # Safari can embed an ICC profile in canvas PNGs. Convert only NEW pixels
    # into the original color space; never transform the original RGBA buffer.
    if overlay.info.get('icc_profile')!=base.info.get('icc_profile'):
        profile=lambda im:ImageCms.ImageCmsProfile(io.BytesIO(im.info['icc_profile'])) if im.info.get('icc_profile') else ImageCms.createProfile('sRGB')
        overlay=ImageCms.profileToProfile(overlay,profile(overlay),profile(base),outputMode='RGBA')
    alpha=base.getchannel('A')
    allowed=(print_alpha if print_alpha is not None else alpha).point(lambda x:255 if x else 0)
    escaped=outside_print_mask(overlay.getchannel('A'),allowed)
    if print_alpha is not None or not allow_draft_expansion:
        overlay.putalpha(ImageChops.multiply(overlay.getchannel('A'),allowed))
    erased=ImageChops.multiply(erase.getchannel('A').point(lambda x:255 if x else 0),alpha.point(lambda x:255 if x else 0))
    touched=ImageChops.lighter(overlay.getchannel('A').point(lambda x:255 if x else 0),erased)
    if backdrop:
        touched=ImageChops.lighter(touched,allowed)
    bounds=touched.getbbox()
    # Erase original pixels *before* applying the moved overlay. Otherwise a
    # relocated object crossing its old bounds was erased again on export.
    reduced=base.copy()
    remaining=ImageChops.subtract(alpha,erased)
    if print_alpha is not None:
        # V1 is already clipped. Recover its original coverage at changed
        # antialiased edges, then apply the common product mask once.
        remaining=mapped_alpha(remaining,print_alpha,bounds,lambda p:
            p['convert'](p['min']((p['a']*255+p['m']/2)/p['max'](p['m'],1),255),'L'))
    reduced.putalpha(remaining)
    merged=Image.alpha_composite(reduced,overlay)
    if backdrop:
        color, opacity=backdrop
        paint=Image.new('RGBA',base.size,ImageColor.getrgb(color))
        paint.putalpha(allowed.point(lambda value:round(value*opacity)))
        merged=Image.alpha_composite(paint,merged)
    if print_alpha is not None:
        merged.putalpha(mapped_alpha(merged.getchannel('A'),print_alpha,bounds,lambda p:
            p['convert']((p['a']*p['m']+127)/255,'L')))
    output=Image.composite(merged,base,touched)
    outside=touched.point(lambda x:0 if x else 255)
    for band in range(4):
        if ImageChops.multiply(ImageChops.difference(base.getchannel(band),output.getchannel(band)),outside).getbbox():raise ValueError('未修改區域像素驗證失敗')
    meta=PngImagePlugin.PngInfo()
    if 'gamma' in base.info:meta.add(b'gAMA',struct.pack('>I',round(base.info['gamma']*100000)))
    if 'srgb' in base.info:meta.add(b'sRGB',bytes([base.info['srgb']]))
    out=io.BytesIO();output.save(out,'PNG',dpi=(720,720),icc_profile=base.info.get('icc_profile'),pnginfo=meta)
    return out.getvalue(),{'bounds':bounds,'changedPixels':sum(touched.histogram()[1:]),'unchangedRGBA':True,
                           'alphaExpansion':bool(escaped and print_alpha is None and allow_draft_expansion)}


def verified_print_mask(app, order_id, original, raw):
    from editable_stickers import render_print_mask
    from order_cutline import resolve_product
    try:
        product,_=resolve_product(app,order_id,original,raw)
        if not product or not product['printReady']:
            return None
        rendered=render_print_mask(product['mask'],original['size'])
        alpha=png(rendered,original['size']).getchannel('A')
        if not alpha.getbbox() or outside_print_mask(png(raw,original['size'],True).getchannel('A'),alpha):
            return None
        return rendered,alpha,product
    except Exception as error:
        app.app.logger.warning('Could not verify production print mask: %s',type(error).__name__)
        return None


def background_selection(objects):
    layers=[obj for obj in objects if 'pixelBackdrop' in obj]
    if not layers:
        return None
    layer=layers[0]
    data=layer['pixelBackdrop']
    if (len(layers)!=1 or layer.get('type')!='rect' or layer.get('visible') is not False
            or not isinstance(data,dict) or not re.fullmatch(r'#[0-9a-fA-F]{6}',str(data.get('color','')))
            or type(data.get('opacity')) not in (int,float) or not 0<=data['opacity']<=1):
        raise ValueError('背景設定無效')
    return data['color'], data['opacity']


def historical_profile(app, order, raw, size):
    found=[]
    for job in app.print_center.store.jobs_for_order(order['id']):
        if job.get('artwork_sha256')!=sha(raw) or not job.get('profile_complete'):continue
        if any(job.get(k) is None for k in FIELDS):continue
        try:
            if any(abs(float(job[k])*720/25.4-size[i])>1 for i,k in enumerate(('width_mm','height_mm'))):continue
            if not all(math.isfinite(float(job[k])) for k in ('width_mm','height_mm','left_mm','top_mm','angle')):continue
        except (TypeError,ValueError):continue
        found.append({'sourceJobId':job['id'],**{k:job[k] for k in FIELDS}})
    if not found:return None
    if len({digest({k:p[k] for k in FIELDS}) for p in found})!=1:return None
    return found[0]


def artwork_document(document):
    """Normalize only the two server-generated, immutable artwork contracts."""
    if document.get('mode')=='pixel-v1':return document
    proof=document.get('revisionPrint') or {}
    if not isinstance(proof,dict):raise ValueError('修改版生產圖驗證資料無效')
    if proof.get('mode')=='layered-v1':return proof
    raise ValueError('此版本尚無可比較的生產圖；請先儲存修改')


def revision_request_key(order_id, revision):
    return 'pixel-' + digest([order_id, revision['version'], revision['content_hash']])[:64]


def submit_revision(service, job, revision_key):
    """One vendor attempt per durable receipt; ambiguous outcomes only query."""
    from print_center import PrintError

    state = job['state']
    if state == 'SENDING':
        updated = datetime.fromisoformat(job['updated_at'].replace('Z', '+00:00'))
        if datetime.now(timezone.utc) - updated < timedelta(seconds=60):
            raise PrintError('REVISION_SEND_IN_PROGRESS', '正在傳送銳印，請稍後按「完成」查詢結果', 409)
    if state in ('UNKNOWN', 'SENDING') or job.get('ambiguous_operation'):
        job = service.reconcile(job['id'], 'pixel-reconcile-' + uuid.uuid4().hex)
        if job['state'] not in ('QUEUED', 'PRINTING', 'COMPLETED') or not job.get('vendor_taskid'):
            raise PrintError('RECONCILE_REQUIRED', '銳印尚未確認接收；請稍後查核，系統不會重送', 409)
        return job
    if state == 'PREPARED':
        previous = service.store.latest_send_request(job['id'])
        prior_key = revision_key
        if previous:
            if previous['status'] == 'IN_PROGRESS':
                raise PrintError('REVISION_SEND_IN_PROGRESS', '傳送結果正在確認，請稍後按「完成」查詢', 409)
            if (previous['status'] != 'FAILED' or (previous.get('response_json') or {}).get('code')
                    not in ('VENDOR_REJECTED', 'SEND_PREFLIGHT_FAILED', 'CONCURRENT_OPERATION')):
                raise PrintError('RECONCILE_REQUIRED', '前次派送尚未證實失敗，請至列印中心查核', 409)
            prior_key = previous['request_key']
        job = service.send(job['id'], 'pixel-send-' + digest(prior_key)[:64], manual_reprint=True)
    if job['state'] in ('QUEUED', 'PRINTING', 'COMPLETED') and job.get('vendor_taskid'):
        return job
    if job['state'] in ('SENDING', 'PREPARED'):
        raise PrintError('REVISION_SEND_IN_PROGRESS', '傳送結果正在確認，請稍後按「完成」查詢', 409)
    raise PrintError('RECONCILE_REQUIRED', '請至列印中心查核此版本的任務狀態', 409)


def install(app, store, admin, actor, signer):
    root='/api/admin/order-design/<order_id>/pixel'
    revision_root='/api/admin/order-design/<order_id>/revision'
    def rows(order_id):
        if not re.fullmatch(r'[A-Za-z0-9-]{1,100}',order_id):raise ValueError('訂單識別無效')
        return store.rows(order_id)
    def row(versions,version):
        r=next((r for r in versions if r['version']==version),None)
        if not r or r['document'].get('mode')!='pixel-v1':raise ValueError('找不到像素修補版本')
        return r
    def asset_url(order_id,version,name):return f'/api/admin/order-design/{order_id}/pixel/assets/{version}/{name}'
    def opened(order_id,r):
        d=copy.deepcopy(r['document'])
        for o in nodes({'objects':d.get('objects',[])}):
            if o.get('type')=='image':o['src']=asset_url(order_id,r['version'],sha(o['src'].encode()))
        for key in ('basePath','outputPath'):
            d[key]=asset_url(order_id,r['version'],key)
        d['previewPath']=asset_url(order_id,1,'preview')
        order=app.commerce.store.order(order_id) or {}
        d['modelName']=order.get('model_name')
        d['styleName']=order.get('style_name')
        d['guidePath']=asset_url(order_id,r['version'],'product-guide')
        token=signer.dumps({'pixel':True,'order':order_id,'version':r['version'],'hash':r['content_hash'],'actor':actor(),'id':uuid.uuid4().hex})
        return app.no_cache_json({'status':'success','design':d,'version':r['version'],'hash':r['content_hash'],'work':token})

    @app.app.route(root+'/open',methods=['POST'])
    @admin
    def open_pixel(order_id):
        versions=rows(order_id)
        if not versions:
            order=app.commerce.store.order(order_id)
            if not order:raise ValueError('訂單不存在')
            design=order.get('design_json') or {}
            if isinstance(design,dict) and (design.get('production') or {}).get('filmFrame'):
                raise ValueError('固定毫米底膜須從原始圖層編輯，以保留封存的座標與出血')
            try:
                raw=read(app,order.get('print_path'));im=png(raw,dpi=True)
            except (OSError,SyntaxError,ValueError) as exc:
                raise ValueError('原始 720 DPI 生產圖缺失或無法解碼，無法載入原圖') from exc
            path=persist_asset(app,order_id,raw)
            d={'mode':'pixel-v1','basePath':path,'baseSha':sha(raw),'outputPath':path,'outputSha':sha(raw),'size':list(im.size),'dpi':720,'profile':historical_profile(app,order,raw,im.size),'objects':[],'factor':max(1,math.ceil(max(im.size)/1000))}
            store.append(order_id,0,d,actor(),'pixel-original')
            versions=rows(order_id)
        if versions[-1]['document'].get('mode')!='pixel-v1':raise ValueError('此訂單已有其他編輯版本，請先核對，避免覆蓋店員工作')
        return opened(order_id,versions[-1])

    @app.app.route(root+'/extract',methods=['POST'])
    @admin
    def extract(order_id):
        data=request.get_json() or {}
        claim=signer.loads(data.get('work',''),max_age=8*3600)
        if not claim.get('pixel') or claim['order']!=order_id or claim['actor']!=actor():
            raise ValueError('編輯工作副本不符')
        selected=store.version(order_id)
        if not selected or selected['version']!=claim['version'] or selected['content_hash']!=claim['hash'] or selected['document'].get('mode')!='pixel-v1':
            raise ValueError('設計已有更新版本，請重新開啟；原稿未變更')
        original=selected['document']
        raw=read(app,original['basePath'])
        if sha(raw)!=original['baseSha']:raise ValueError('原生產圖片雜湊不符')
        result=(select_polygon(raw,data['polygon'],original['factor']) if 'polygon' in data else
                select_rectangle(raw,data['rectangle'],original['factor'])
                if 'rectangle' in data else select_component(raw,data.get('x'),data.get('y'),original['factor']))
        return app.no_cache_json({'status':'success','bounds':result['bounds'],'pixels':result['pixels'],
             'cutout':'data:image/png;base64,'+base64.b64encode(result['cutout']).decode(),
             'erase':'data:image/png;base64,'+base64.b64encode(result['erase']).decode(),
             'eraseHash':sha(result['erase'])})

    @app.app.route(root+'/assets/<int:version>/<name>')
    @admin
    def asset(order_id,version,name):
        current=store.version(order_id,version)
        if not current or current['document'].get('mode')!='pixel-v1':
            raise ValueError('找不到像素修補版本')
        d=current['document']
        if name=='product-guide':
            from order_cutline import product_guide
            # Alignment belongs to the immutable base, even when a later
            # draft has lost send eligibility because its alpha expanded.
            original=current if version==1 else store.version(order_id,1)
            guide, notice=product_guide(app,order_id,original['document'])
            return app.no_cache_json({'status':'success','guide':guide,'notice':notice})
        paths={sha(o['src'].encode()):o['src'] for o in nodes({'objects':d['objects']}) if o.get('type')=='image'}
        paths.update({k:d[k] for k in ('basePath','outputPath')})
        if name not in paths and name != 'preview':
            raise ValueError('素材不存在')
        if name == 'preview':
            raw = read(app, d['basePath'])
            if sha(raw) != d['baseSha']:
                raise ValueError('原生產圖片雜湊不符')
            raw = lightweight_preview(raw)
        else:
            raw = read(app, paths[name])
        response = send_file(io.BytesIO(raw), mimetype='image/png')
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.app.route(root+'/save',methods=['POST'])
    @admin
    def save(order_id):
        multipart = request.mimetype == 'multipart/form-data'
        data = request.form if multipart else (request.get_json() or {})
        claim=signer.loads(data.get('work',''),max_age=8*3600)
        if not claim.get('pixel') or claim['order']!=order_id or claim['actor']!=actor():raise ValueError('編輯工作副本不符')
        versions=rows(order_id)
        current=row(versions,claim['version'])
        if current['content_hash']!=claim['hash']:raise ValueError('編輯工作副本不符')
        base=current['document'];raw=read(app,base['basePath'])
        if sha(raw)!=base['baseSha']:raise ValueError('V1 原圖雜湊不符')
        if multipart:
            if data.get('tiles') == str(TILE_EDGE):
                overlay = erase = request.files
            else:
                overlay, erase = (upload_png(request.files, name) for name in ('overlay', 'erase'))
            metadata = upload_png(request.files, 'objects')
            objects = json.loads(metadata)
        else:
            overlay, erase = decode(data.get('overlay')), decode(data.get('erase'))
            objects = copy.deepcopy(data.get('objects'))
        validate({'render_contract_version':'editable-text-v1','orderDesignVersion':1,'logicalCanvas':dict(zip(('width','height'),[n/base['factor'] for n in base['size']])),'objects':objects})
        mask=verified_print_mask(app,order_id,versions[0]['document'],raw)
        output,proof=compose(raw,overlay,erase,allow_draft_expansion=True,backdrop=background_selection(objects),
                             print_alpha=mask[1] if mask else None)
        if not proof['bounds'] and base['outputSha']==base['baseSha']:raise ValueError('沒有可保存的修補內容')
        archived = {
            asset_url(order_id, version['version'], sha(o['src'].encode())): o['src']
            for version in versions if version['document'].get('mode') == 'pixel-v1'
            for o in nodes({'objects':version['document']['objects']}) if o.get('type')=='image'
        }
        total=0
        for o in nodes({'objects':objects}):
            if o.get('type')=='image':
                if isinstance(o.get('src'),str) and o['src'] in archived:
                    o['src']=archived[o['src']]
                    continue
                ref=o.get('src')
                if multipart and isinstance(ref,str) and re.fullmatch(r'layer-[0-9]+',ref):
                    source=upload_png(request.files,ref)
                    png(source)
                else:
                    source=decode(ref)
                total+=len(source)
                if total>70000000:raise ValueError('新增素材容量過大')
                o['src']=persist_asset(app,order_id,source)
        profile=None
        if mask:
            mask_png,_,product=mask
            proof['printMask']={'path':persist_asset(app,order_id,mask_png),'sha256':sha(mask_png),
                                'sourceSha256':sha(product['mask'])}
            profile=product['historical']
        from order_cutline import render_pixel_mockup
        mockup = render_pixel_mockup(output, mask[2] if mask else None)
        d={**base,'objects':objects,'outputPath':persist_asset(app,order_id,output),'outputSha':sha(output),
           'mockupPath':persist_asset(app,order_id,mockup),'profile':profile,'proof':proof}
        result=store.append(order_id,claim['version'],d,actor(),claim['id'])
        if not result['ok']:return app.no_cache_json({'status':'error','msg':'其他店員已保存，請重新開啟；目前畫布仍保留'},409)
        return opened(order_id,row(rows(order_id),result['version']))

    @app.app.route(revision_root+'/review',methods=['POST'])
    @admin
    def review_revision(order_id):
        data=request.get_json() or {}
        r=next((r for r in rows(order_id) if r['version']==data.get('version') and r['content_hash']==data.get('hash')),None)
        if not r:raise ValueError('設計版本已變更，請重新開啟後比較')
        d=artwork_document(r['document'])
        if not d.get('outputPath'):raise ValueError(d.get('reason') or '缺少可比較的生產圖')
        return app.no_cache_json({'status':'success','version':r['version'],'hash':r['content_hash'],
            'design':{'basePath':f'/api/admin/order-design/{order_id}/revision/assets/{r["version"]}/basePath',
                      'outputPath':f'/api/admin/order-design/{order_id}/revision/assets/{r["version"]}/outputPath',
                      'basePreview':f'/api/admin/order-design/{order_id}/revision/assets/{r["version"]}/basePreview',
                      'outputPreview':f'/api/admin/order-design/{order_id}/revision/assets/{r["version"]}/outputPreview',
                      'profile':bool(d.get('profile'))},
            'enabled':os.environ.get('ORDER_PIXEL_REPRINT_ENABLED')=='true'})

    @app.app.route(revision_root+'/assets/<int:version>/<name>')
    @admin
    def revision_asset(order_id,version,name):
        r=next((r for r in rows(order_id) if r['version']==version),None)
        preview_key = {'basePreview':'basePath', 'outputPreview':'outputPath'}.get(name)
        name = preview_key or name
        if not r or name not in ('basePath','outputPath'):raise ValueError('生產圖不存在')
        d=artwork_document(r['document']);path=d.get(name)
        if not path:raise ValueError('生產圖尚未通過驗證')
        raw=read(app,path)
        if sha(raw)!=d['baseSha' if name=='basePath' else 'outputSha']:raise ValueError('生產圖雜湊不符')
        png(raw,d['size'],True)
        if preview_key:
            raw = lightweight_preview(raw)
        response=send_file(io.BytesIO(raw),mimetype='image/png');response.headers['Cache-Control']='private, no-store';response.headers['X-Content-Type-Options']='nosniff';return response

    def print_version(order_id,data):
        if os.environ.get('ORDER_PIXEL_REPRINT_ENABLED')!='true':raise ValueError('修改版送印尚未啟用；可先保存與比較')
        versions=rows(order_id)
        r=next((r for r in versions if r['version']==int(data.get('version',0))),None)
        if not r:raise ValueError('找不到設計版本')
        if r['version']<2 or r['content_hash']!=data.get('hash'):raise ValueError('請重新比較並確認此版本')
        if versions[-1]['version']!=r['version']:raise ValueError('已有更新設計版本，請重新比較並確認')
        d=artwork_document(r['document'])
        if not d.get('outputPath'):raise ValueError(d.get('reason') or '這個版本尚未產生可驗證的生產圖')
        if d.get('mode')=='pixel-v1' and not (d.get('proof') or {}).get('printMask'):
            raise ValueError('此草稿尚未依可驗證的商品刀圖產生生產圖，禁止送印')
        if not d.get('profile'):raise ValueError('缺少與 V1 雜湊相符的歷史列印定位，禁止送印')
        raw=read(app,d['outputPath'])
        if sha(raw)!=d['outputSha']:raise ValueError('V2 生產圖雜湊不符')
        output_image=png(raw,d['size'],True)
        original=read(app,d['basePath'])
        if sha(original)!=d['baseSha']:raise ValueError('V1 生產圖雜湊不符')
        png(original,d['size'],True)
        if d.get('mode')=='pixel-v1':
            proof=d['proof']['printMask']
            mask=read(app,proof['path'])
            if sha(mask)!=proof['sha256'] or outside_print_mask(output_image.getchannel('A'),
                                                               png(mask,d['size']).getchannel('A')):
                raise ValueError('生產圖含有刀圖以外或鏡頭孔的像素，禁止送印')
        app.print_center._assert_order_printable(app.print_center._order(order_id))
        return r

    @app.app.route(revision_root+'/confirm',methods=['POST'])
    @app.app.route(root+'/confirm',methods=['POST'])
    @admin
    def confirm(order_id):
        data=request.get_json() or {};r=print_version(order_id,data)
        from remanufacture_orders import enabled, identity
        if enabled() or app.commerce.store.order(identity(order_id,r['version'],r['content_hash'])):
            raise ValueError('請從編輯器按「完成」建立或查核重製訂單')
        if data.get('confirm')!='compared-v1-v2':raise ValueError('請先比較 V1／V2 並人工確認')
        reason=str(data.get('reason') or '').strip();cost=data.get('costCents')
        if not reason or len(reason)>500 or type(cost)!=int or not 0<=cost<=100000000:raise ValueError('請填寫重印原因及有效成本')
        from pixel_print_store import authorize
        result=authorize(app,order_id,r,actor(),reason,cost)
        if not result.get('ok'):raise ValueError('版本已變更或已有未結束／不明列印任務，請先查核')
        return app.no_cache_json({'status':'success','jobId':result['job']['id'],'msg':'已建立獨立任務，尚未傳送銳印'})

    @app.app.route(revision_root+'/send',methods=['POST'])
    @app.app.route(root+'/send',methods=['POST'])
    @admin
    def send(order_id):
        data=request.get_json() or {};r=print_version(order_id,data)
        from remanufacture_orders import enabled, identity
        if enabled() or app.commerce.store.order(identity(order_id,r['version'],r['content_hash'])):
            raise ValueError('請從編輯器按「完成」建立或查核重製訂單')
        key=revision_request_key(order_id,r)
        record=app.print_center.store.request(key)
        if not record or record['request_hash']!=r['content_hash']:raise ValueError('此版本尚未人工確認')
        from print_center import PrintError
        try:job=app.print_center.send(record['job_id'],'pixel-send-'+digest(key)[:64],manual_reprint=True)
        except PrintError as exc:return app.no_cache_json({'status':'error','msg':str(exc),'code':exc.code},exc.status)
        if job['state']=='PREPARED':return app.no_cache_json({'status':'error','msg':'此版本未傳送；請到列印中心查核阻擋原因，勿重複建立送印任務','code':'REVISION_SEND_NOT_STARTED'},409)
        return app.no_cache_json({'status':'success','jobId':job['id'],'state':job['state']})

    @app.app.route(revision_root+'/finish',methods=['POST'])
    @admin
    def finish_revision(order_id):
        from time import perf_counter
        started = perf_counter()
        from pixel_print_store import authorize
        from print_center import PrintError
        from remanufacture_orders import create, enabled, identity

        data = request.get_json() or {}
        if not isinstance(data, dict) or type(data.get('version')) is not int or not isinstance(data.get('hash'), str):
            raise ValueError('缺少已儲存的設計版本')
        remake = enabled()
        candidate_id = identity(order_id, data['version'], data['hash'])
        child_id = candidate_id if remake else None
        # Once created, a lost response or a vendor timeout resumes the
        # immutable child even if someone has since saved another parent draft.
        child = app.commerce.store.order(candidate_id)
        verified = perf_counter()
        if child and not remake:
            raise ValueError('此版本已有重製訂單，請查看訂單後台的派送紀錄')
        if child and child.get('remake_source_id') == order_id and child.get('remake_source_hash') == data['hash']:
            jobs = app.print_center.store.jobs_for_order(child_id)
            job = next((row for row in jobs if row['attempt_no'] == 1), None)
        else:
            revision = print_version(order_id, data)
            verified = perf_counter()
            if remake:
                job = create(app, order_id, revision, actor())
            else:
                job = authorize(app, order_id, revision, actor(), '由訂單編輯器完成並送交銳印', 0).get('job')
        if not job:
            return app.no_cache_json({'status':'error','code':'REVISION_PRINT_BLOCKED',
                'msg':'此版本已送印、已變更，或缺少可核對的列印資料，請查看版本與送印紀錄'}, 409)
        prepared = perf_counter()
        key = child_id or revision_request_key(order_id, revision)
        try:
            job = submit_revision(app.print_center, job, key)
        except PrintError as exc:
            message = str(exc)
            if child_id:
                message = f'重製訂單 {child_id} 已保存。{message}'
            if exc.code == 'RECONCILE_REQUIRED':
                message += '。請再按「完成」查核原任務'
            return app.no_cache_json({'status':'error','msg':message,'code':exc.code,'orderId':child_id}, exc.status)
        ended = perf_counter()
        if ended-started>=1:
            app.app.logger.warning('revision_finish_ms verification=%d prepare=%d submit=%d total=%d',
                (verified-started)*1000, (prepared-verified)*1000, (ended-prepared)*1000, (ended-started)*1000)
        return app.no_cache_json({'status':'success','version':data['version'],'jobId':job['id'],
            **({'orderId':child_id} if child_id else {}),
            'state':job['state'],'vendorTaskId':str(job['vendor_taskid'])})
