"""Pre-archive immutable checkout artwork. The token never authorizes a sale."""
import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from flask import request
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.wsgi import LimitedStream

from design_sources import cleanup_plan, identity, owner, release, schedule_cleanup
from object_storage import r2_client, uses_r2

TTL = 60 * 60
_SLOTS = threading.BoundedSemaphore(2)
_CHECKOUT_LIMIT = 36 * 1024 * 1024
_METADATA_LIMIT = 6 * 1024 * 1024  # allow the legacy Unicode JSON manifest envelope


def _read_part(name, limit):
    parts = request.files.getlist(name)
    if len(parts) != 1:
        raise ValueError('購物車缺少必要檔案或檔案重複')
    raw = parts[0].stream.read(limit + 1)
    if len(raw) > limit:
        raise RequestEntityTooLarge()
    return raw


def _read_png_part(name, remaining):
    raw = _read_part(name, remaining)
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('圖片不是有效 PNG')
    return raw


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def catalog_stamp(model, style):
    from catalog_products import product_type
    from physical_film import KEY, MODE, PAGES, ROTATED_XY
    from print_center import _complete_model_style_profile
    profile = _complete_model_style_profile(model, style['id'])
    keys = ('preview_mask_img', 'print_line_img', 'print_w', 'print_h', 'print_x', 'print_y', 'print_angle')
    if profile and KEY in profile:
        keys += (KEY, PAGES, ROTATED_XY)
        if profile.get(MODE):
            keys += (MODE,)
    return canonical_hash([model['id'], style['id'], product_type(model), style.get('price'),
                           (style.get('model_colors') or {}).get(model['id'], style.get('colors')),
                           [(profile or {}).get(key) for key in keys], model.get('preview_mask_img')])


def signer(app):
    return URLSafeSerializer(app.app.secret_key, salt='prepared-checkout-v1')


def load_ticket(app, token, key):
    try:
        if not isinstance(token, str) or len(token) > 8 * 1024 * 1024:
            raise ValueError
        claims = signer(app).loads(token)
        if claims['owner'] != owner(app) or claims['key'] != key:
            raise ValueError
        return claims
    except (BadSignature, KeyError, TypeError, ValueError) as exc:
        raise ValueError('購物車的生產檔案憑證無效，請重新確認') from exc


def artifact_paths(app, order_id):
    paths = [f'orders/{order_id}/print.png', f'orders/{order_id}/preview.png']
    return paths if app.USE_SUPABASE else [path.replace('/', '_') for path in paths]


def archive_design(app, design, order_id, model, style_id, paths, *, parallel_sources=False):
    from physical_film import KEY
    from print_center import _complete_model_style_profile
    from editable_stickers import configured, nodes, snapshot
    if configured(design):
        return snapshot(app, design, order_id, model, style_id, paths, parallel_sources=parallel_sources)
    if KEY in (_complete_model_style_profile(model, style_id) or {}):
        raise ValueError('此底膜需使用最新版編輯器，請重新載入並儲存設計')
    if isinstance(design, dict):
        if design.get('render_contract_version'):
            raise ValueError('不支援此生產結構版本')
        if isinstance(design.get('objects'), list) and any(
                str(obj.get('role') or '').startswith('editable-sticker-') for obj in nodes(design)):
            raise ValueError('文字貼紙缺少新版生產結構，不可降級送印')
    return design


def verify_production_png(raw, design):
    from physical_film import pixels
    production = design.get('production') if isinstance(design, dict) else None
    frame = production.get('filmFrame') if isinstance(production, dict) else None
    if frame:
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(raw)) as image:
            if image.size != pixels(frame) or any(abs(x - 720) > .05 for x in image.info.get('dpi', (0, 0))):
                raise ValueError('底膜 720 DPI 生產圖與含出血尺寸不一致，請重新產生預覽')


def install(app):
    def too_large():
        return app.no_cache_json({'status':'error','code':'CHECKOUT_TOO_LARGE',
            'msg':'購物車上傳超過限制，設計資料上限 6 MB，檔案與資料合計上限 36 MB'}, 413)

    @app.app.route('/api/checkout-preparation', methods=['GET'])
    def checkout_session():
        owner(app)
        return app.no_cache_json({'status':'success'})

    @app.app.route('/api/checkout-preparation', methods=['POST'])
    def prepare_checkout():
        from commerce_patch import _shop
        from catalog_products import film_ready
        from security_perf import _limited

        started = time.monotonic()
        binary = request.mimetype == 'multipart/form-data'
        try:
            if binary:
                if (request.content_length or 0) > _CHECKOUT_LIMIT:
                    return too_large()
                if request.content_length is None:
                    # Chunked uploads must not inherit the 96 MiB admin upload
                    # allowance. Limit the stream before multipart parsing.
                    request.stream = LimitedStream(request.stream, _CHECKOUT_LIMIT, is_max=True)
                metadata = _read_part('metadata', _METADATA_LIMIT)
                remaining = _CHECKOUT_LIMIT - len(metadata)
                data = json.loads(metadata.decode('utf-8'))
            else:
                data = request.get_json(silent=True)
        except RequestEntityTooLarge:
            return too_large()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return app.no_cache_json({
                'status':'error','msg':'購物車資料格式無效',
                **({'code':'INVALID_BINARY_PREPARATION'} if binary else {}),
            }, 400)
        key = data.get('idempotency_key')
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', key):
            return app.no_cache_json({'status':'error','msg':'缺少購物車識別'}, 400)
        client = owner(app)
        blocked, _ = _limited('checkout-preparation', client, 30, 1800)
        if blocked:
            return app.no_cache_json({'status':'error','msg':'購物車檔案準備過於頻繁，請稍後再試'}, 429)
        if not _SLOTS.acquire(blocking=False):
            return app.no_cache_json({'status':'error','code':'PREPARATION_BUSY','msg':'正在準備其他設計，請稍後再試'}, 503)
        received = time.monotonic()
        design = data.get('design_json')
        try:
            shop = _shop(app)
            model = next((m for m in shop['models'] if m['id'] == data.get('model_id') and m.get('status', True)), None)
            style = next((s for s in shop['styles'] if s['id'] == data.get('style_id') and s.get('status', True)), None)
            if not model or not style or not film_ready(model, style):
                raise ValueError('手機型號或手機殼款式尚未設定或已停用')
            stamp = catalog_stamp(model, style)
            catalog_ready = time.monotonic()
            if binary:
                print_raw = _read_png_part('print_file', remaining)
                if data.get('reuse_print_as_preview') is True:
                    if request.files.getlist('mockup_file'):
                        raise ValueError('預覽檔案格式無效')
                    preview_raw = print_raw
                else:
                    preview_raw = _read_png_part('mockup_file', remaining - len(print_raw))
            else:
                print_raw = app.decode_png_data_url(data.get('print_file'))
                preview_raw = app.decode_png_data_url(data.get('mockup_file'))
            art = canonical_hash([identity(app, design), hashlib.sha256(print_raw).hexdigest(),
                                  hashlib.sha256(preview_raw).hexdigest()])
            # No shared final keys between preflights. A retry can reuse the
            # order request key and logical art fingerprint without overwrites.
            order_id = f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
            decoded = time.monotonic()
            cleanup_plan(app, order_id)
            intent_ready = time.monotonic()
            parallel_sources = uses_r2()
            if parallel_sources:
                r2_client()  # Construct boto3's shared client before starting worker threads.
            frozen = archive_design(app, design, order_id, model, style['id'], [],
                                    parallel_sources=parallel_sources)
            verify_production_png(print_raw, frozen)
            archive_ready = time.monotonic()
            with ThreadPoolExecutor(max_workers=2) as pool:
                writes = [pool.submit(app.upload_private_bytes, f'orders/{order_id}/{name}', raw)
                          for name, raw in (('print.png', print_raw), ('preview.png', preview_raw))]
                for future in writes:
                    future.result()
            images_ready = time.monotonic()
            expires = int(time.time()) + TTL
            ticket = signer(app).dumps(dict(owner=client, key=key, order=order_id, expires=expires,
                model=model['id'], style=style['id'], catalog=stamp, artwork=art, design=frozen))
            if len(ticket) > 8 * 1024 * 1024:
                raise ValueError('設計資料太大，請減少圖層後再試')
            # The private cleanup intent remains valid beyond ticket expiry.
            # Checkout has no storage deletion or archival work on its hot path.
            release(app, design)
            finished = time.monotonic()
            if finished - started >= 1:
                ms = lambda start, end: round((end - start) * 1000)
                app.app.logger.warning(
                    'checkout_preparation_timing format=%s bytes=%d body_ms=%d catalog_ms=%d '
                    'verify_input_ms=%d cleanup_intent_ms=%d archive_validate_ms=%d images_write_ms=%d finalize_ms=%d total_ms=%d',
                    'multipart' if binary else 'json', request.content_length or 0,
                    ms(started, received), ms(received, catalog_ready), ms(catalog_ready, decoded),
                    ms(decoded, intent_ready), ms(intent_ready, archive_ready),
                    ms(archive_ready, images_ready), ms(images_ready, finished), ms(started, finished),
                )
            return app.no_cache_json({'status':'success','ticket':ticket,'expiresAt':expires})
        except RequestEntityTooLarge:
            return too_large()
        except ValueError as exc:
            return app.no_cache_json({'status':'error','msg':str(exc)}, 400)
        except Exception as exc:
            app.app.logger.warning('Checkout preparation failed: %s', type(exc).__name__)
            return app.no_cache_json({'status':'error','msg':'購物車檔案暫時無法準備，請重試'}, 503)
        finally:
            _SLOTS.release()
            schedule_cleanup(app)
