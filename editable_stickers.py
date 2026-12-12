"""Editable-text JSON contract and isolated Fabric production renderer. No vendor calls."""
import base64
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import tempfile
import time
import logging
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from bisect import bisect_left
from urllib.parse import urlsplit

from PIL import Image
from object_storage import ASSET_ROUTE, bucket as file_bucket, public_asset_key, uses_r2

VERSION = 'editable-text-v1'
ROOT = Path(__file__).resolve().parent
FONTS = {'jf-openhuninn': 'static/fonts/jf-openhuninn-2.1.ttf', 'NotoSansTC': 'static/fonts/NotoSansTC.woff2'}
STICKER_FONTS=set(FONTS)
FONTS.update({name:'static/fonts/'+name+'.woff2' for name in ('BF-Arimo','BF-ArimoItalic','BF-Tinos','BF-TinosBold','BF-TinosItalic','BF-TinosBoldItalic','BF-Caveat','BF-Emoji','BF-SerifTC')})
LEGACY_FONTS={'Arial':'BF-Arimo, NotoSansTC, BF-Emoji','sans-serif':'NotoSansTC, BF-Emoji','serif':'BF-Tinos, BF-SerifTC, BF-Emoji','cursive':'BF-Caveat, jf-openhuninn, BF-Emoji','Times New Roman':'BF-Tinos, BF-SerifTC, BF-Emoji'}
MAX_BYTES = 70 * 1024 * 1024
MAX_SOURCE_PIXELS = 64000000
_RENDER_SLOT = threading.BoundedSemaphore(1)


class ProductionRenderError(ValueError):
    """Verified rebuild failure; callers decide retry versus operator review."""
    def __init__(self, code, stage, message, *, retryable=False, exit_code=None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.retryable = retryable
        self.exit_code = exit_code


@contextmanager
def _render_stage(app, order, stage, code, message, *, retryable=False):
    started = time.monotonic()
    logger = getattr(getattr(app, 'app', None), 'logger', logging.getLogger(__name__))
    # Never log design JSON, customer text, private paths, URLs or worker stderr.
    record = {'order_ref': hashlib.sha256(str(order.get('id', '')).encode()).hexdigest()[:12], 'stage': stage}
    try:
        yield
    except Exception as cause:
        error = cause if isinstance(cause, ProductionRenderError) else ProductionRenderError(code, stage, message, retryable=retryable)
        record.update(stage=error.stage, code=error.code, retryable=error.retryable,
                      elapsed_ms=round((time.monotonic()-started)*1000),
                      exception_type=type(cause).__name__,
                      cause_type=type(cause.__cause__ or cause).__name__)
        if error.exit_code is not None:record['exit_code'] = error.exit_code
        logger.warning('production_render_failed %s', json.dumps(record, separators=(',', ':')))
        if error is cause:raise
        raise error from cause
    else:
        record['elapsed_ms'] = round((time.monotonic()-started)*1000)
        logger.info('production_render_stage %s', json.dumps(record, separators=(',', ':')))


def _worker_failure(exc):
    """Classify bounded known signatures without exposing Chromium's payload."""
    stderr = (exc.stderr or '') if isinstance(exc.stderr, str) else ''
    lowered = stderr.lower()
    if any(s in lowered for s in ("executable doesn't exist", 'please run the following command to download new browsers', 'host system is missing dependencies', 'error while loading shared libraries')):
        return ProductionRenderError('PRODUCTION_RENDERER_UNAVAILABLE', 'worker', '生產 renderer 或其系統套件未安裝完成，請檢查部署', exit_code=exc.returncode)
    if any(s in stderr for s in ('字型載入失敗', '字型版本不一致', '字型尚未準備好', '字型契約缺失')):
        return ProductionRenderError('PRODUCTION_FONT_LOAD_FAILED', 'worker', '生產 renderer 無法驗證或載入固定字型', exit_code=exc.returncode)
    return ProductionRenderError('PRODUCTION_RENDERER_FAILED', 'worker', '生產 renderer 執行中斷，尚未送印', retryable=True, exit_code=exc.returncode)


@lru_cache(maxsize=16)
def glyph_ranges(family):
    manifest=json.loads((ROOT/'static/fonts/editable-font-manifest.json').read_text(encoding='utf-8'))
    ranges=manifest[family]['ranges']
    return ranges,[b for a,b in ranges]


def check_glyphs(family,text):
    ranges,ends=glyph_ranges(family)
    for ch in text:
        point=ord(ch);index=bisect_left(ends,point)
        if point not in (9,10,13) and (index>=len(ranges) or ranges[index][0]>point):
            raise ValueError('字型不支援部分字元，請更換字型或文字')


def check_ordinary_font(family,text):
    mapped=LEGACY_FONTS.get(family,family)
    if mapped in STICKER_FONTS:return check_glyphs(mapped,text)
    if mapped not in set(LEGACY_FONTS.values())|{'BF-Emoji'}:raise ValueError('請先選擇站內固定字型')
    families=mapped.split(', ')
    for ch in text:
        if ord(ch) in (9,10,13,0x200d,0xfe0e,0xfe0f):continue
        for part in families:
            try:check_glyphs(part,ch);break
            except ValueError:pass
        else:raise ValueError('站內固定字型不支援部分字元')


def normalized_area(value):
    if not isinstance(value, dict):
        raise ValueError('文字安全區缺失')
    out = {}
    for name in ('x', 'y', 'width', 'height'):
        n = value.get(name)
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or not 0 <= n <= 1:
            raise ValueError('文字安全區需為 0～1 座標')
        out[name] = n
    if not out['width'] or not out['height'] or out['x'] + out['width'] > 1.000001 or out['y'] + out['height'] > 1.000001:
        raise ValueError('文字安全區超出對話框')
    return out


def numeric(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(label + '格式錯誤')
    return value


def text_style(value):
    if not isinstance(value, dict) or value.get('fontFamily') not in STICKER_FONTS:
        raise ValueError('請選站內字型')
    out = {key: value.get(key) for key in ('text', 'fontFamily', 'fontWeight', 'fontStyle', 'fill', 'stroke', 'textAlign')}
    if not isinstance(out['text'], str) or len(out['text']) > 2000:
        raise ValueError('文字最多 2000 字')
    check_glyphs(out['fontFamily'],out['text'])
    if str(out['fontWeight']) not in ('100','200','300','400','500','600','700','800','900','normal','bold') or out['fontStyle'] not in ('normal', 'italic') or out['textAlign'] not in ('left', 'center', 'right'):
        raise ValueError('文字樣式格式錯誤')
    for key in ('fill', 'stroke'):
        if out[key] is not None and (not isinstance(out[key], str) or len(out[key]) > 64 or any(x in out[key].lower() for x in ('url(', '<', '>'))):
            raise ValueError('文字顏色格式錯誤')
    for key, low, high in (('fontSize', 1, 1000), ('minFontSize', 1, 1000), ('strokeWidth', 0, 30), ('charSpacing', -100, 1000), ('lineHeight', .8, 3)):
        out[key] = numeric(value.get(key), low, high, key)
    if out['minFontSize'] > out['fontSize']:
        raise ValueError('最小字級不可大於設定字級')
    return out


def configured(design):
    if not isinstance(design,dict):return False
    objects=design.get('objects')
    tagged=isinstance(objects,list) and any(isinstance(o,dict) and o.get('templateLayerId') for o in objects)
    return design.get('render_contract_version')==VERSION or bool(design.get('layer_contract_version') or design.get('templateBinding') or tagged)


def nodes(design):
    count = 0
    def visit(items, depth=0):
        nonlocal count
        if not isinstance(items, list) or depth > 4:
            raise ValueError('設計物件結構無效')
        for item in items:
            count += 1
            if count > 300 or not isinstance(item, dict):
                raise ValueError('設計物件過多或無效')
            yield item
            if 'objects' in item:
                yield from visit(item['objects'], depth + 1)
            if item.get('clipPath'):
                yield from visit([item['clipPath']], depth + 1)
    yield from visit(design.get('objects'))
    assets=design.get('sourceAssets',[])
    if assets:
        if not isinstance(assets,list) or any(not isinstance(o,dict) or o.get('type')!='image' or o.get('objects') or o.get('clipPath') for o in assets):raise ValueError('附加原始素材無效')
        yield from visit(assets)


def validate(design):
    if not configured(design) or design.get('render_contract_version')!=VERSION or design.get('truncated'):
        raise ValueError('新版文字貼紙缺少可重建設計')
    if design.get('background') is not None and not isinstance(design['background'],str):
        raise ValueError('不支援程式化背景')
    logical = design.get('logicalCanvas') or {}
    for key in ('width', 'height'):
        numeric(logical.get(key), 1, 2000, '畫布' + key)
    if logical['width'] * logical['height'] > 2000000:
        raise ValueError('設計畫布過大')
    pairs = {}
    allowed = {'image', 'textbox', 'text', 'i-text', 'rect', 'circle', 'ellipse', 'triangle', 'line', 'polygon', 'polyline', 'path', 'group'}
    for item in nodes(design):
        if item.get('type') not in allowed:
            raise ValueError('不支援的設計物件')
        for key in ('fill', 'stroke', 'backgroundColor'):
            if item.get(key) is not None and not isinstance(item[key], str):
                from multilayer_templates import validate_gradient
                if design.get('layer_contract_version')!='multilayer-v1' or key!='fill':raise ValueError('不支援動態圖案或程式化填色')
                validate_gradient(item[key])
        if item.get('filters'):
            raise ValueError('請先套用圖片濾鏡再保存')
        for key in ('left', 'top', 'width', 'height', 'scaleX', 'scaleY', 'angle', 'opacity'):
            if key in item:
                numeric(item[key], -100000, 100000, key)
        if item['type'] == 'image' and not (item.get('src') or item.get('sourceRef')):
            raise ValueError('缺少原始圖片')
        if item['type'] in ('text', 'textbox', 'i-text'):
            if not isinstance(item.get('text'),str) or len(item['text'])>2000:
                raise ValueError('文字最多 2000 字')
            numeric(item.get('fontSize'),1,1000,'字級')
            if item.get('role')=='editable-sticker-text':
                if item.get('fontFamily') not in STICKER_FONTS:raise ValueError('文字貼紙必須使用站內字型')
                check_glyphs(item['fontFamily'],item['text'])
            else:check_ordinary_font(item.get('fontFamily'),item['text'])
            def style_values(value,depth=0):
                if depth>5:raise ValueError('文字樣式過於複雜')
                if isinstance(value,list):
                    for part in value:style_values(part,depth+1)
                elif isinstance(value,dict):
                    for key,part in value.items():
                        if key=='fontFamily' and part!=item['fontFamily']:raise ValueError('請對整段文字使用同一站內字型')
                        if key=='fontSize':numeric(part,1,1000,'字級')
                        if key in ('fill','stroke','textBackgroundColor') and part is not None and not isinstance(part,str):raise ValueError('不支援程式化文字填色')
                        if isinstance(part,(list,dict)):style_values(part,depth+1)
            style_values(item.get('styles',{}))
        if item.get('path') and len(item['path'])>5000:
            raise ValueError('向量路徑過於複雜')
        role = item.get('role')
        if role in ('editable-sticker-bg', 'editable-sticker-text'):
            if item.get('type') != ('image' if role.endswith('-bg') else 'textbox'):
                raise ValueError('文字貼紙物件類型錯誤')
            instance = item.get('editableStickerInstanceId')
            if not isinstance(instance, str) or not 1 <= len(instance) <= 100 or not item.get('editableStickerId'):
                raise ValueError('文字貼紙識別缺失')
            group = pairs.setdefault(instance, {})
            if role in group:
                raise ValueError('重複的文字貼紙成員')
            group[role] = item
            if role.endswith('-text'):
                normalized_area(item.get('textArea'))
                text_style({**item, 'fontSize': item.get('requestedFontSize', item.get('fontSize'))})
    multilayer=design.get('layer_contract_version')=='multilayer-v1'
    if (not pairs and not multilayer and design.get('orderDesignVersion') != 1) or any(set(p) != {'editable-sticker-bg', 'editable-sticker-text'} for p in pairs.values()):
        raise ValueError('文字貼紙缺少圖片或文字')
    if any(p['editable-sticker-bg']['editableStickerId'] != p['editable-sticker-text']['editableStickerId'] for p in pairs.values()):
        raise ValueError('文字貼紙成員識別不一致')
    if any(item.get('templateLayerId') for item in nodes(design)) and not multilayer:raise ValueError('多圖層設計不可降級送印')
    return design


def image_bytes(raw, *, transparent=False):
    if not raw or len(raw) > 50 * 1024 * 1024:
        raise ValueError('原始圖片容量無效')
    with Image.open(io.BytesIO(raw)) as image:
        if image.format not in ('PNG', 'JPEG', 'WEBP') or image.width * image.height > 32000000:
            raise ValueError('原始圖片格式或像素數無效')
        dimensions = image.size
        image.verify()
    if transparent:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format != 'PNG' or 'A' not in image.getbands() or image.getchannel('A').getextrema()[0] == 255:
                raise ValueError('對話框需使用透明 PNG')
    return dimensions


def public_image(app, url):
    asset = public_asset_key(getattr(app, 'SUPABASE_URL', ''),
                             getattr(app, 'SUPABASE_PUBLIC_BUCKET', ''), url)
    if asset and (uses_r2() or url.startswith(ASSET_ROUTE)):
        raw = file_bucket(app, private=False).download(asset)
    elif url.startswith('/static/') and not urlsplit(url).query:
        path = (ROOT / url.lstrip('/')).resolve()
        if not path.is_relative_to(ROOT / 'static'):
            raise ValueError('圖片路徑無效')
        raw = path.read_bytes()
    else:
        # URL comes only from admin-owned profile/assets, never arbitrary customer URLs.
        from ai_remove_provider import _public_url
        raw = None
        for _ in range(4):
            _public_url(url)
            response = app.requests.get(url, timeout=15, stream=True, allow_redirects=False)
            try:
                if response.is_redirect:
                    from urllib.parse import urljoin
                    url = urljoin(url, response.headers['Location']);continue
                response.raise_for_status();parts=[];length=0
                for chunk in response.iter_content(65536):
                    length += len(chunk)
                    if length > 50 * 1024 * 1024:raise ValueError('原始圖片過大')
                    parts.append(chunk)
                raw=b''.join(parts);break
            finally:response.close()
        if raw is None:raise ValueError('圖片重新導向過多')
    image_bytes(raw)
    return raw


def _source_batches(items, parallel):
    # At most three simultaneous operations and 12 MiB of small originals.
    # A single large source is allowed (existing limits) but runs by itself.
    count, byte_budget = (3, 12 * 1024 * 1024) if parallel else (1, 0)
    batch, total = [], 0
    for pair in items:
        size = pair[1]['bytes']
        if batch and (len(batch) == count or total + size > byte_budget):
            yield batch
            batch, total = [], 0
        batch.append(pair)
        total += size
    if batch:
        yield batch


def _snapshot_sources(app, design, order_id, claims, upload_paths, parallel):
    from design_sources import stored_path, read
    layered = design.get('layer_contract_version') == 'multilayer-v1'
    if layered:
        from multilayer_templates import verify_source
        items_by_source = {}
        for item in nodes(design):
            if item['type'] == 'image':
                items_by_source.setdefault(item['sourceRef'], []).append(item)

    def verified(entry):
        source, claim = entry
        raw = read(app, stored_path(app, claim))
        digest = hashlib.sha256(raw).hexdigest()
        if len(raw) != claim['bytes'] or digest != claim['sha256']:
            raise ValueError('原始素材驗證失敗')
        if layered:
            for item in items_by_source.get(source, ()):
                verify_source(design, item, raw)
        return source, digest, (claim['width'], claim['height']), raw

    def upload(entry):
        intended, raw = entry
        app.upload_private_bytes(intended, raw)

    result = {}
    promoted = set(upload_paths)
    parallel = parallel and len(claims) > 1
    with (ThreadPoolExecutor(max_workers=3) if parallel else nullcontext()) as pool:
        run = pool.map if pool else map
        for batch in _source_batches(claims.items(), parallel):
            writes = {}
            # Validate the entire bounded batch before writing any of its files.
            verified_batch = list(run(verified, batch))
            for source, digest, size, raw in verified_batch:
                intended = f'orders/{order_id}/sources/{digest}.png'
                path = intended if app.USE_SUPABASE else intended.replace('/', '_')
                if path not in promoted:
                    promoted.add(path)
                    upload_paths.append(path)
                    writes[intended] = raw
                result[source] = (path, size)
            for _ in run(upload, writes.items()):
                pass
            del writes, verified_batch, raw
    # The executor joins all in-flight writes on errors before caller cleanup.
    return result


def snapshot(app, design, order_id, model, style_id, upload_paths, *, parallel_sources=False):
    from print_center import _complete_model_style_profile
    from catalog_products import product_type
    from physical_film import EDGE, frame_for, validate_png
    design=validate(copy.deepcopy(design))
    if design.get('layer_contract_version')=='multilayer-v1':
        from multilayer_templates import verify_design
        verify_design(app,design)
    hashes={family:hashlib.sha256((ROOT/file).read_bytes()).hexdigest() for family,file in FONTS.items()}
    if design.get('fontHashes')!=hashes:raise ValueError('字型版本已更新，請重新開啟設計')
    profile=_complete_model_style_profile(model, style_id)
    if not profile:raise ValueError('型號與殼款尚未完成生產設定')
    if design.get('modelId') != model['id'] or design.get('styleId') != style_id:
        raise ValueError('設計與訂單型號／殼款不一致')
    for key, source in (('printW','print_w'),('printH','print_h')):
        if abs(float((design.get('production') or {}).get(key,0))-float(profile[source])) > .001:
            raise ValueError('生產尺寸已更新，請重新設計')
    frame = frame_for(profile) if product_type(model) == 'camera_film' else None
    if (design.get('production') or {}).get('filmFrame') != frame:
        raise ValueError('底膜的物理座標或出血設定已更新，請重新開啟設計')
    if frame:
        logical = design['logicalCanvas']
        if design.get('orderDesignVersion') != 1 or (frame['version'] != EDGE and abs(
            logical['width'] / logical['height'] - frame['width'] / frame['height']
        ) > .00001):
            raise ValueError('底膜設計未使用已校準的實物畫布')
    from design_sources import receipt
    seen={};total=0
    pixels=0
    for item in nodes(design):
        if item['type'] != 'image':continue
        src=item.get('sourceRef')
        if src not in seen:
            if not isinstance(src,str) or item.get('src'):
                raise ValueError('新版訂單必須先上傳原始素材，不可嵌入圖片資料')
            claim=receipt(app,src,design.get('sourceCheckout'))
            intrinsic=item.get('sourceSize') or {'width':item.get('width'),'height':item.get('height')}
            if item.get('sourceSha256')!=claim['sha256'] or (intrinsic.get('width'),intrinsic.get('height'))!=(claim['width'],claim['height']):raise ValueError('原始素材引用與尺寸不一致')
            total+=claim['bytes'];pixels+=claim['width']*claim['height']
            if total > MAX_BYTES:raise ValueError('設計原始素材總容量過大')
            if pixels>MAX_SOURCE_PIXELS:raise ValueError('原始素材總像素過多，請減少圖片')
            seen[src]=claim
    # The renderer decodes the frozen mask as well as sources. Apply the same
    # total pixel budget here before promoting any private order artifacts.
    mask=public_image(app,profile['print_line_img'])
    if frame:
        validate_png(mask, frame)
    mask_width,mask_height=image_bytes(mask)
    if frame and frame['version'] == EDGE and abs(
        logical['width'] / logical['height'] - mask_width / mask_height
    ) > .00001:
        raise ValueError('底膜設計未保留原印圖比例')
    if pixels+mask_width*mask_height>MAX_SOURCE_PIXELS:
        raise ValueError('原始素材與生產遮罩總像素過多，請減少圖片')
    seen = _snapshot_sources(app, design, order_id, seen, upload_paths, parallel_sources)
    for item in nodes(design):
        if item['type']!='image':continue
        src=item['sourceRef']
        path,size=seen[src]
        intrinsic=item.get('sourceSize') or {'width':item.get('width'),'height':item.get('height')}
        if (intrinsic.get('width'),intrinsic.get('height')) != size:raise ValueError('原始圖片尺寸與結構不一致')
        for key,extent,limit in (('cropX','width',size[0]),('cropY','height',size[1])):
            start=item.get(key,0)
            if not isinstance(start,(int,float)) or start<0 or start+item[extent]>limit+.001 or item[extent]<=0:raise ValueError('圖片裁切超出原始素材')
        item['src']=path;item.pop('sourceRef',None)
    intended=f'orders/{order_id}/sources/print-mask.png'
    mask_path=intended if app.USE_SUPABASE else intended.replace('/','_')
    upload_paths.append(mask_path);app.upload_private_bytes(intended,mask)
    design['production']={'printW':float(profile['print_w']),'printH':float(profile['print_h']), 'maskPath':mask_path,'maskUrl':profile['print_line_img']}
    if frame:
        design['production']['filmFrame'] = frame
    design['fontHashes']=hashes
    if design.get('orderDesignVersion') == 1:
        from order_designs import checkout_context
        checkout_context(app, design, order_id, model, style_id, profile, upload_paths)
    design.pop('sourceCheckout',None)
    if design.get('layer_contract_version')=='multilayer-v1':
        from multilayer_templates import seal
        seal(app,design,order_id)
    return design


def _worker(payload):
    from playwright.sync_api import sync_playwright
    resources=payload['resources']
    html='<html><head></head><body><script src="/static/vendor/fabric-5.3.1.min.js"></script><script src="/static/front-print-mask.js"></script><script src="/static/editable-sticker-core-v1.js"></script><script src="/static/multilayer-template-core-v1.js"></script></body></html>'
    scripts={'/static/vendor/fabric-5.3.1.min.js','/static/front-print-mask.js','/static/editable-sticker-core-v1.js','/static/multilayer-template-core-v1.js'}
    with sync_playwright() as p:
        browser=p.chromium.launch()
        try:
            context=browser.new_context(service_workers='block')
            def serve(route):
                parsed=urlsplit(route.request.url);path=parsed.path
                if parsed.hostname != 'renderer.invalid':return route.abort()
                if path=='/':return route.fulfill(status=200,body=html,content_type='text/html')
                if path in scripts:return route.fulfill(status=200,body=(ROOT/path.lstrip('/')).read_bytes(),content_type='text/javascript')
                if path=='/static/fonts/editable-font-manifest.json':return route.fulfill(status=200,body=(ROOT/path.lstrip('/')).read_bytes(),content_type='application/json')
                if path in resources:return route.fulfill(status=200,body=base64.b64decode(resources[path]),content_type='image/png')
                if path.lstrip('/') in FONTS.values():return route.fulfill(status=200,body=(ROOT/path.lstrip('/')).read_bytes(),content_type='font/ttf')
                return route.abort()
            context.route('**/*',serve);page=context.new_page();page.goto('https://renderer.invalid/')
            if payload.get('maskOnly'):
                result=page.evaluate('p=>BenfuwanPrintMask.renderProductionMask(p.mask,p.width,p.height)',payload)
            else:
                result=page.evaluate('p=>BenfuwanEditableSticker.render(p.design,p.mask,p.width,p.height,p.preview,p.productType)',payload)
            print(json.dumps(result),flush=True)
        finally:browser.close()


def render_print_mask(raw, size):
    """Use the storefront 720 DPI mask rasterizer for an immutable pixel base."""
    width,height=size
    if width<=0 or height<=0 or width*height>18000000:raise ValueError('印刷蒙版尺寸無效')
    image_bytes(raw)
    path='/asset/print-mask.png'
    payload={'maskOnly':True,'mask':'https://renderer.invalid'+path,
             'resources':{path:base64.b64encode(raw).decode('ascii')},'width':width,'height':height}
    if not _RENDER_SLOT.acquire(timeout=5):raise ValueError('生產重繪忙碌，請稍後再試')
    try:
        result=subprocess.run([sys.executable,str(Path(__file__)),'--worker'],input=json.dumps(payload),
                              text=True,encoding='utf-8',capture_output=True,timeout=30,check=True)
        return base64.b64decode(json.loads(result.stdout).split(',',1)[1],validate=True)
    finally:
        _RENDER_SLOT.release()


def render(app, order, profile, read, *, include_mockup=False):
    with _render_stage(app, order, 'contract', 'PRODUCTION_DESIGN_INVALID', '設計結構無法安全重建'):
        design=validate(copy.deepcopy(order.get('design_json')))
        if design.get('layer_contract_version')=='multilayer-v1':
            from multilayer_templates import verify_seal
            verify_seal(app,design,order['id'])
        contract=design['production']
        for field,key in (('width_mm','printW'),('height_mm','printH')):
            if abs(float(profile[field])-float(contract[key]))>.001:
                raise ProductionRenderError('PRODUCTION_GEOMETRY_MISMATCH', 'geometry', '生產尺寸已更新，生產圖無法重建')
    with _render_stage(app, order, 'fonts', 'PRODUCTION_FONT_UNAVAILABLE', '固定字型檔案無法讀取，請檢查部署'):
        for family,path in FONTS.items():
            if design.get('fontHashes',{}).get(family)!=hashlib.sha256((ROOT/path).read_bytes()).hexdigest():
                raise ProductionRenderError('PRODUCTION_FONT_MISMATCH', 'fonts', '字型版本不一致，生產圖無法重建')
    resources={};source_cache={};pixels=0;prefix=f'orders/{order["id"]}/sources/' if app.USE_SUPABASE else f'orders_{order["id"]}_sources_'
    def resource(path):
        nonlocal pixels
        if not isinstance(path,str) or not path.startswith(prefix) or '..' in path or '\\' in path:raise ValueError('原始素材不屬於此訂單')
        if path in source_cache:return source_cache[path]
        try:raw=read(path)
        except Exception as exc:
            error_code=getattr(exc, 'code', None)
            status=str(getattr(exc, 'status', '') or getattr(exc, 'status_code', ''))
            if error_code=='PRINT_FILE_INVALID':
                raise ProductionRenderError('PRODUCTION_SOURCE_INVALID', 'sources', '原始素材不是有效 PNG，禁止送印') from exc
            if status in ('401','403'):
                raise ProductionRenderError('PRODUCTION_STORAGE_ACCESS_DENIED', 'sources', '原始素材存取權限不足，請檢查設定') from exc
            if status=='400':
                raise ProductionRenderError('PRODUCTION_STORAGE_REQUEST_INVALID', 'sources', '原始素材儲存路徑或請求設定無效') from exc
            missing=isinstance(exc, FileNotFoundError) or error_code=='PRINT_FILE_MISSING' or status=='404'
            raise ProductionRenderError('PRODUCTION_SOURCE_MISSING' if missing else 'PRODUCTION_STORAGE_READ_FAILED', 'sources', '原始素材不存在' if missing else '原始素材暫時無法讀取，尚未送印', retryable=not missing) from exc
        w,h=image_bytes(raw);pixels+=w*h
        if pixels>MAX_SOURCE_PIXELS:raise ValueError('原始素材總像素過多，生產圖無法重建')
        url='/asset/'+hashlib.sha256(raw).hexdigest()+'.png';resources[url]=base64.b64encode(raw).decode();source_cache[path]='https://renderer.invalid'+url;return source_cache[path]
    with _render_stage(app, order, 'sources', 'PRODUCTION_SOURCE_INVALID', '原始素材格式、範圍或容量無法安全重建'):
        for item in nodes(design):
            if item['type']=='image':item['src']=resource(item['src'])
        mask=resource(contract['maskPath'])
        context=design.get('editorContext') or {}
        preview=resource(context.get('previewPath') or contract['maskPath']) if include_mockup else None
    with _render_stage(app, order, 'geometry', 'PRODUCTION_GEOMETRY_INVALID', '生產尺寸無效'):
        width=int(math.floor(float(profile['width_mm'])*720/25.4+.5));height=int(math.floor(float(profile['height_mm'])*720/25.4+.5))
        if contract.get('filmFrame'):
            from physical_film import pixels
            width, height = pixels(contract['filmFrame'])
        if width<=0 or height<=0 or width*height>18000000:raise ValueError('生產尺寸無效')
    with _render_stage(app, order, 'admission', 'PRODUCTION_RENDERER_BUSY', '生產重繪忙碌，請稍後再試', retryable=True):
        if not _RENDER_SLOT.acquire(timeout=5):raise ValueError('renderer slot unavailable')
    try:
        with _render_stage(app, order, 'worker', 'PRODUCTION_RENDERER_FAILED', '生產 renderer 執行中斷，尚未送印', retryable=True):
            try:
                result=subprocess.run([sys.executable,str(Path(__file__)),'--worker'],input=json.dumps({'design':design,'resources':resources,'mask':mask,'width':width,'height':height,'preview':preview,'productType':context.get('productType')}),text=True,encoding='utf-8',capture_output=True,timeout=90,check=True)
            except subprocess.TimeoutExpired as exc:
                raise ProductionRenderError('PRODUCTION_RENDERER_TIMEOUT', 'worker', '生產 renderer 超過時間限制，尚未送印', retryable=True) from exc
            except subprocess.CalledProcessError as exc:raise _worker_failure(exc) from exc
            except OSError as exc:
                raise ProductionRenderError('PRODUCTION_RENDERER_UNAVAILABLE', 'worker', '生產 renderer 無法啟動，請檢查部署') from exc
    finally:_RENDER_SLOT.release()
    with _render_stage(app, order, 'output', 'PRODUCTION_RENDERER_OUTPUT_INVALID', '生產 renderer 回傳無效圖片，禁止送印'):
        output=json.loads(result.stdout)
        layouts=output['layouts']
        if not isinstance(layouts,list):raise ValueError('生產圖文字配置無效')
        raw=base64.b64decode(output['png'].split(',',1)[1],validate=True)
        if image_bytes(raw)!=(width,height):raise ValueError('生產圖尺寸不一致')
        image=Image.open(io.BytesIO(raw));buffer=io.BytesIO();image.save(buffer,'PNG',dpi=(720,720));raw=buffer.getvalue()
    with _render_stage(app, order, 'storage', 'PRODUCTION_STORAGE_WRITE_FAILED', '生產圖暫時無法保存，尚未送印', retryable=True):
        try:path=store_generated(app,f'orders/{order["id"]}/rendered/{hashlib.sha256(raw).hexdigest()}.png',raw)
        except ValueError as exc:
            if str(exc)=='生產圖保存衝突':raise ProductionRenderError('PRODUCTION_STORAGE_CONFLICT', 'storage', str(exc)) from exc
            raise
    if include_mockup:
        mockup=base64.b64decode(output['mockup'].split(',',1)[1],validate=True)
        if max(image_bytes(mockup))>1200:
            raise ValueError('商品預覽尺寸無效')
        return path,raw,layouts,mockup
    return path,raw,layouts


def store_generated(app,path,raw):
    """Immutable artifact; concurrent retries cannot expose a partly-written PNG."""
    if app.USE_SUPABASE:
        try:return app.upload_private_bytes(path,raw)
        except Exception as exc:
            try:existing=file_bucket(app, private=True).download(path)
            except Exception:raise ValueError('生產圖無法保存') from exc
            if existing!=raw:raise ValueError('生產圖保存衝突') from exc
            return path
    filename=path.replace('/','_');full=Path(app.SAVE_DIR)/filename
    if full.exists():
        if full.read_bytes()!=raw:raise ValueError('生產圖保存衝突')
        return filename
    with tempfile.NamedTemporaryFile(dir=app.SAVE_DIR,delete=False) as temp:
        temp.write(raw);temporary=Path(temp.name)
    try:os.replace(temporary,full)
    finally:temporary.unlink(missing_ok=True)
    return filename


def delete_order_sources(app, order):
    """Delete owned sources and generated artifacts after permanent order deletion."""
    order_id=order['id']
    if not __import__('re').fullmatch(r'[A-Za-z0-9-]+',order_id):raise ValueError('訂單識別無效')
    if app.USE_SUPABASE:
        bucket=file_bucket(app, private=True)
        for folder in ('sources','rendered'):
            prefix=f'orders/{order_id}/{folder}'
            while True:
                rows=bucket.list(prefix,{'limit':100})
                paths=[prefix+'/'+r['name'] for r in rows if '/' not in r['name'] and '\\' not in r['name'] and r['name'] not in ('.','..')]
                if not paths:break
                bucket.remove(paths)
    else:
        for folder in ('sources','rendered'):
            for path in Path(app.SAVE_DIR).glob(f'orders_{order_id}_{folder}_*'):
                path.unlink(missing_ok=True)


if __name__=='__main__' and '--worker' in sys.argv:
    _worker(json.load(sys.stdin))
