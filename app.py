from flask import g, Flask, request, jsonify, send_file, session, redirect, url_for, send_from_directory, Response
import os
import sys
import json
import time
import base64
import uuid
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import re
from ai_quota import (
    AiQuotaRejected,
    AiQuotaUnavailable,
    PersistentAiQuota,
    QUOTA_UNAVAILABLE_MESSAGE,
)
from commerce_store import CommerceError
from object_storage import (
    asset_url, bucket as file_bucket, rewrite_catalog_assets, uses_r2, valid_asset_key,
)
from io import BytesIO

try:
    import requests
except Exception:
    requests = None

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'dev_only_change_me')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'fan123')
app.config['MAX_CONTENT_LENGTH'] = 36 * 1024 * 1024
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes')


def production_admin_password_ready():
    """Fail closed when production password authentication is not configured safely."""
    if os.environ.get('BENFUWAN_PRODUCTION') != '1':
        return True
    configured = (os.environ.get('ADMIN_PASSWORD') or '').strip()
    return bool(configured and configured != 'fan123' and len(configured) >= 12)

# === Local fallback ===
SAVE_DIR = 'orders'
STATIC_DIR = 'static'
STICKER_DIR = os.path.join(STATIC_DIR, 'stickers')
MATERIAL_DIR = os.path.join(STATIC_DIR, 'materials')
DATA_FILE = 'shop_data.json'
ASSETS_FILE = 'assets.json'
TEMPLATES_FILE = 'templates.json'

for d in [SAVE_DIR, STATIC_DIR, STICKER_DIR, MATERIAL_DIR]:
    os.makedirs(d, exist_ok=True)

# PostgreSQL rehearsal is explicit; retain the existing backend when not selected.
SUPABASE_URL = os.environ.get('SUPABASE_URL', '').strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '').strip()
SUPABASE_PUBLIC_BUCKET = os.environ.get('SUPABASE_PUBLIC_BUCKET', 'case-assets').strip() or 'case-assets'
SUPABASE_PRIVATE_BUCKET = os.environ.get('SUPABASE_PRIVATE_BUCKET', 'case-private').strip() or 'case-private'
POSTGRES_MODE = os.environ.get('FAN_DATABASE_BACKEND', '').strip().lower() == 'postgres'
if POSTGRES_MODE:
    from postgres_data import PostgresData
    dsn = os.environ.get('DATABASE_URL', '').strip()
    if not dsn or not uses_r2() or os.environ.get('R2_ROLLBACK_MIRROR','').lower() == 'true':
        raise RuntimeError('PostgreSQL requires DATABASE_URL and R2 without Supabase mirror')
    SUPABASE_URL = os.environ.get('LEGACY_CATALOG_ORIGIN','').strip()
    # Existing stores share this adapter slot; no Supabase client is constructed.
    SUPABASE = PostgresData(dsn)
else:
    try:
        from supabase import create_client
    except ImportError:
        create_client = None
    SUPABASE = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY) if (
        SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and create_client
    ) else None
USE_SUPABASE = SUPABASE is not None
AI_QUOTA = PersistentAiQuota(lambda: SUPABASE if USE_SUPABASE else None)

# === Self-hosted AI background removal (Runpod Serverless worker) ===
RUNPOD_API_KEY = os.environ.get('RUNPOD_API_KEY', '').strip()
RUNPOD_ENDPOINT_ID = os.environ.get('RUNPOD_ENDPOINT_ID', '').strip()
RUNPOD_API_BASE = os.environ.get('RUNPOD_API_BASE', 'https://api.runpod.ai/v2').strip().rstrip('/')
AI_MODEL_NAME = os.environ.get('AI_MODEL_NAME', 'ZhengPeng7/BiRefNet').strip() or 'ZhengPeng7/BiRefNet'
AI_REMOVE_BG_TIMEOUT = max(60, min(300, int(os.environ.get('AI_REMOVE_BG_TIMEOUT', '300') or 300)))
AI_POLL_INTERVAL = max(0.5, min(5.0, float(os.environ.get('AI_POLL_INTERVAL', '2') or 2)))
AI_HTTP_TIMEOUT = max(5, min(30, int(os.environ.get('AI_HTTP_TIMEOUT', '15') or 15)))
AI_RETRY_FAILED_JOB = os.environ.get('AI_RETRY_FAILED_JOB', 'true').lower() in ('1', 'true', 'yes')
AI_MAX_INPUT_BYTES = 6 * 1024 * 1024
AI_ENABLED = bool(RUNPOD_API_KEY and RUNPOD_ENDPOINT_ID and requests)
KOUKOUTU_API_KEY = os.environ.get('KOUKOUTU_API_KEY', '').strip()
AI_REMOVE_PROVIDER = os.environ.get('AI_REMOVE_PROVIDER', 'runpod').strip().lower()

DEFAULT_SHOP_DATA = {
    'brands': ['Apple', 'Samsung', 'Google', 'OPPO'],
    'models': [
        {'id':'model_apple_11','brand':'Apple','name':'iPhone 11','status':True},
        {'id':'model_apple_11_pro','brand':'Apple','name':'iPhone 11 Pro','status':True},
        {'id':'model_apple_11_pro_max','brand':'Apple','name':'iPhone 11 Pro Max','status':True},
        {'id':'model_apple_12','brand':'Apple','name':'iPhone 12','status':True},
        {'id':'model_apple_12_pro','brand':'Apple','name':'iPhone 12 Pro','status':True},
        {'id':'model_apple_12_pro_max','brand':'Apple','name':'iPhone 12 Pro Max','status':True},
        {'id':'model_apple_13','brand':'Apple','name':'iPhone 13','status':True},
        {'id':'model_apple_13_pro','brand':'Apple','name':'iPhone 13 Pro','status':True},
        {'id':'model_apple_13_pro_max','brand':'Apple','name':'iPhone 13 Pro Max','status':True},
        {'id':'model_apple_14','brand':'Apple','name':'iPhone 14','status':True},
        {'id':'model_apple_14_pro','brand':'Apple','name':'iPhone 14 Pro','status':True},
        {'id':'model_apple_14_pro_max','brand':'Apple','name':'iPhone 14 Pro Max','status':True},
        {'id':'model_apple_15','brand':'Apple','name':'iPhone 15','status':True},
        {'id':'model_apple_15_pro','brand':'Apple','name':'iPhone 15 Pro','status':True},
        {'id':'model_apple_15_pro_max','brand':'Apple','name':'iPhone 15 Pro Max','status':True},
        {'id':'model_apple_16','brand':'Apple','name':'iPhone 16','status':True},
        {'id':'model_apple_16_pro','brand':'Apple','name':'iPhone 16 Pro','status':True},
        {'id':'model_apple_16_pro_max','brand':'Apple','name':'iPhone 16 Pro Max','status':True},
        {'id':'model_apple_17','brand':'Apple','name':'iPhone 17','status':True},
        {'id':'model_apple_17_pro','brand':'Apple','name':'iPhone 17 Pro','status':True},
        {'id':'model_apple_17_pro_max','brand':'Apple','name':'iPhone 17 Pro Max','status':True}
    ],
    'styles': [
        {'id':'style_clear','name':'透明殼','colors':['透明'],'price':390,'status':True,'print_x':0,'print_y':0,'print_w':80,'print_h':160,'mask_img':'','line_img':''},
        {'id':'style_black','name':'黑邊殼','colors':['黑'],'price':450,'status':True,'print_x':0,'print_y':0,'print_w':80,'print_h':160,'mask_img':'','line_img':''},
        {'id':'style_color','name':'彩色邊框','colors':['粉','藍','紫'],'price':490,'status':True,'print_x':0,'print_y':0,'print_w':80,'print_h':160,'mask_img':'','line_img':''},
        {'id':'style_armor','name':'防摔殼','colors':['透明','黑'],'price':520,'status':True,'print_x':0,'print_y':0,'print_w':80,'print_h':160,'mask_img':'','line_img':''},
        {'id':'style_magsafe','name':'磁吸殼','colors':['透明'],'price':580,'status':True,'print_x':0,'print_y':0,'print_w':80,'print_h':160,'mask_img':'','line_img':''}
    ]
}
DEFAULT_ASSETS = {'stickers': [], 'categories': ['全部', '可愛', 'Y2K', '文字']}
DEFAULT_TEMPLATES = {'templates': [], 'categories': ['全部', '熱門']}
STALE_DATA_MESSAGE = '資料已被其他分頁或裝置更新，請重新載入後再修改；本次沒有覆蓋伺服器資料。'


class StaleDataError(RuntimeError):
    code = 'STALE_DATA'
    status = 409

    def __init__(self):
        super().__init__(STALE_DATA_MESSAGE)


def local_load_json(filepath, default_data):
    if not os.path.exists(filepath):
        local_save_json(filepath, default_data)
        return json.loads(json.dumps(default_data, ensure_ascii=False))
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'{filepath} JSON 格式損壞：{exc}')


def local_save_json(filepath, data):
    tmp = filepath + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, filepath)


@contextmanager
def _local_store_lock(filepath):
    lock_path = filepath + '.lock'
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    handle = open(lock_path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b'\0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _local_json_version(filepath, data):
    generation_path = filepath + '.version'
    try:
        with open(generation_path, 'r', encoding='ascii') as handle:
            generation = handle.read().strip() or 'legacy'
    except FileNotFoundError:
        generation = 'legacy'
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return f'local:{generation}:{hashlib.sha256(canonical).hexdigest()}'


def _save_local_generation(filepath, generation):
    target = filepath + '.version'
    tmp = target + '.tmp'
    with open(tmp, 'w', encoding='ascii') as handle:
        handle.write(generation)
    os.replace(tmp, target)


def _cloud_get_json_versioned(key, local_file, default_data):
    if not USE_SUPABASE:
        with _local_store_lock(local_file):
            data = local_load_json(local_file, default_data)
            return data, _local_json_version(local_file, data)
    try:
        result = SUPABASE.table('app_store').select('value,updated_at').eq('key', key).limit(1).execute()
        if result.data:
            row = result.data[0]
            if not row.get('updated_at'):
                raise RuntimeError(f'Supabase {key} 缺少 updated_at')
            return row.get('value') or default_data, str(row['updated_at'])
        seed = local_load_json(local_file, default_data)
        try:
            SUPABASE.table('app_store').insert({'key': key, 'value': seed}).execute()
        except Exception:
            # Another worker may have inserted the same seed concurrently.
            pass
        result = SUPABASE.table('app_store').select('value,updated_at').eq('key', key).limit(1).execute()
        if not result.data or not result.data[0].get('updated_at'):
            raise RuntimeError(f'Supabase 無法建立 {key}')
        row = result.data[0]
        return row.get('value') or default_data, str(row['updated_at'])
    except Exception as exc:
        raise RuntimeError(f'Supabase 讀取 {key} 失敗：{exc}')


def cloud_get_json_versioned(key, local_file, default_data):
    value, version = _cloud_get_json_versioned(key, local_file, default_data)
    if uses_r2() and key in ('shop_data', 'assets', 'templates'):
        value = rewrite_catalog_assets(SUPABASE_URL, SUPABASE_PUBLIC_BUCKET, value)
    return value, version


def cloud_get_json(key, local_file, default_data):
    value = _cloud_get_json_versioned(key, local_file, default_data)[0]
    if uses_r2() and key in ('shop_data', 'assets', 'templates'):
        value = rewrite_catalog_assets(SUPABASE_URL, SUPABASE_PUBLIC_BUCKET, value)
    return value


def cloud_compare_and_swap_json(key, local_file, data, expected_version):
    if not isinstance(expected_version, str) or not expected_version:
        raise StaleDataError()
    if not isinstance(data, dict):
        raise ValueError('Payload 必須是 JSON object')
    if not USE_SUPABASE:
        with _local_store_lock(local_file):
            defaults = {
                'shop_data': DEFAULT_SHOP_DATA,
                'templates': DEFAULT_TEMPLATES,
                'assets': DEFAULT_ASSETS,
            }
            current = local_load_json(local_file, defaults.get(key, {}))
            if _local_json_version(local_file, current) != expected_version:
                raise StaleDataError()
            local_save_json(local_file, data)
            generation = uuid.uuid4().hex
            _save_local_generation(local_file, generation)
            return _local_json_version(local_file, data)
    try:
        new_timestamp = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        result = (SUPABASE.table('app_store')
                  .update({'value': data, 'updated_at': new_timestamp})
                  .eq('key', key)
                  .eq('updated_at', expected_version)
                  .select('updated_at')
                  .execute())
        if not result.data:
            raise StaleDataError()
        version = result.data[0].get('updated_at')
        if not version:
            raise RuntimeError(f'Supabase 儲存 {key} 未回傳版本')
        return str(version)
    except StaleDataError:
        raise
    except Exception as exc:
        raise RuntimeError(f'Supabase 儲存 {key} 失敗：{exc}')


def cloud_save_json(key, local_file, data):
    if not isinstance(data, dict):
        raise ValueError('Payload 必須是 JSON object')
    if key in ('shop_data', 'templates'):
        raise RuntimeError(f'{key} 必須使用帶版本的 compare-and-swap 儲存')
    if not USE_SUPABASE:
        local_save_json(local_file, data)
        return
    try:
        SUPABASE.table('app_store').upsert({'key': key, 'value': data}).execute()
    except Exception as exc:
        raise RuntimeError(f'Supabase 儲存 {key} 失敗：{exc}')


def no_cache_json(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


def _supabase_public_url(path):
    if uses_r2():
        return asset_url(path)
    res = file_bucket(sys.modules[__name__], private=False).get_public_url(path)
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        return res.get('publicUrl') or res.get('publicURL') or res.get('public_url') or ''
    return str(res)


def _supabase_signed_url(path, expires=3600):
    res = file_bucket(sys.modules[__name__], private=True).create_signed_url(path, expires)
    if isinstance(res, dict):
        return res.get('signedURL') or res.get('signedUrl') or res.get('signed_url') or ''
    return ''


def upload_public_file(file_storage, folder):
    if not file_storage or not file_storage.filename:
        raise ValueError('沒有選擇檔案')
    mime = (file_storage.mimetype or '').lower()
    if mime not in ('image/png', 'image/jpeg', 'image/webp'):
        raise ValueError('只允許 PNG / JPG / WEBP 圖片')
    raw = file_storage.read()
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise ValueError('圖片需小於 10MB')
    ext = {'image/png':'png','image/jpeg':'jpg','image/webp':'webp'}[mime]
    name = f'{folder}/{uuid.uuid4().hex}.{ext}'
    if USE_SUPABASE:
        try:
            file_bucket(sys.modules[__name__], private=False).upload(name, raw, file_options={'content-type': mime})
            return _supabase_public_url(name)
        except Exception as exc:
            raise RuntimeError(f'圖片雲端上傳失敗：{exc}')
    local_dir = STICKER_DIR if folder == 'stickers' else MATERIAL_DIR
    local_name = os.path.basename(name)
    with open(os.path.join(local_dir, local_name), 'wb') as f:
        f.write(raw)
    local_folder = 'stickers' if folder == 'stickers' else 'materials'
    return f'/static/{local_folder}/{local_name}'


def upload_private_bytes(path, raw, mime='image/png'):
    if USE_SUPABASE:
        file_bucket(sys.modules[__name__], private=True).upload(path, raw, file_options={'content-type': mime})
        return path
    filename = path.replace('/', '_')
    with open(os.path.join(SAVE_DIR, filename), 'wb') as f:
        f.write(raw)
    return filename


def delete_private_path(path):
    if not path:
        return True
    try:
        if USE_SUPABASE:
            file_bucket(sys.modules[__name__], private=True).remove([path])
        else:
            fp = os.path.join(SAVE_DIR, path)
            if os.path.exists(fp):
                os.remove(fp)
        return True
    except Exception as exc:
        print('cleanup warning:', exc)
        return False


def decode_png_data_url(value, max_bytes=36 * 1024 * 1024):
    prefix = 'data:image/png;base64,'
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError('圖片資料格式錯誤')
    try:
        raw = base64.b64decode(value[len(prefix):], validate=True)
    except Exception:
        raise ValueError('圖片 Base64 無法解析')
    if len(raw) > max_bytes:
        raise ValueError(f'圖片超過 {max_bytes // (1024 * 1024)} MB')
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('圖片不是有效 PNG')
    return raw


def _runpod_headers(include_json=False):
    headers = {'Authorization': f'Bearer {RUNPOD_API_KEY}'}
    if include_json:
        headers['Content-Type'] = 'application/json'
    return headers


def _runpod_json(resp, action):
    if resp.status_code < 200 or resp.status_code >= 300:
        detail = (resp.text or '').strip()[:500]
        raise RuntimeError(f'{action}失敗（HTTP {resp.status_code}）：{detail or "沒有錯誤內容"}')
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f'{action}回傳格式錯誤') from exc
    if not isinstance(data, dict):
        raise RuntimeError(f'{action}回傳內容不是 JSON object')
    return data


def _runpod_submit(payload):
    endpoint = f'{RUNPOD_API_BASE}/{RUNPOD_ENDPOINT_ID}/run'
    resp = requests.post(
        endpoint,
        headers=_runpod_headers(include_json=True),
        json=payload,
        timeout=AI_HTTP_TIMEOUT,
    )
    data = _runpod_json(resp, 'AI 工作送出')
    job_id = str(data.get('id') or '').strip()
    if not job_id:
        raise RuntimeError('AI 工作送出成功但沒有 Job ID')
    return job_id, data


def _runpod_status(job_id):
    endpoint = f'{RUNPOD_API_BASE}/{RUNPOD_ENDPOINT_ID}/status/{job_id}'
    resp = requests.get(endpoint, headers=_runpod_headers(), timeout=AI_HTTP_TIMEOUT)
    if resp.status_code in (408, 425, 429, 500, 502, 503, 504):
        return {
            'status': 'TRANSIENT_HTTP',
            '_http_status': resp.status_code,
            '_detail': (resp.text or '')[:300],
        }
    return _runpod_json(resp, 'AI 狀態查詢')


def _runpod_retry(job_id):
    endpoint = f'{RUNPOD_API_BASE}/{RUNPOD_ENDPOINT_ID}/retry/{job_id}'
    resp = requests.post(endpoint, headers=_runpod_headers(), timeout=AI_HTTP_TIMEOUT)
    return _runpod_json(resp, 'AI 工作重試')


def _runpod_cancel(job_id):
    if not job_id:
        return
    try:
        endpoint = f'{RUNPOD_API_BASE}/{RUNPOD_ENDPOINT_ID}/cancel/{job_id}'
        requests.post(endpoint, headers=_runpod_headers(), timeout=min(AI_HTTP_TIMEOUT, 8))
    except Exception as exc:
        print('runpod cancel warning:', repr(exc))


def _runpod_wait_for_result(job_id, deadline):
    retried = False
    last_status = 'IN_QUEUE'
    transient_errors = 0

    while time.monotonic() < deadline:
        try:
            result = _runpod_status(job_id)
        except (requests.Timeout, requests.ConnectionError) as exc:
            transient_errors += 1
            print('runpod status transient network error:', job_id, repr(exc))
            time.sleep(min(AI_POLL_INTERVAL, max(0.1, deadline - time.monotonic())))
            continue

        status = str(result.get('status') or '').upper()
        if status == 'TRANSIENT_HTTP':
            transient_errors += 1
            print('runpod status transient http:', job_id, result.get('_http_status'))
            time.sleep(min(AI_POLL_INTERVAL, max(0.1, deadline - time.monotonic())))
            continue

        transient_errors = 0
        last_status = status or last_status

        if status == 'COMPLETED':
            return result, retried

        if status in ('FAILED', 'TIMED_OUT') and AI_RETRY_FAILED_JOB and not retried:
            retry_result = _runpod_retry(job_id)
            retry_status = str(retry_result.get('status') or '').upper()
            if retry_status in ('IN_QUEUE', 'IN_PROGRESS'):
                retried = True
                last_status = retry_status
                time.sleep(min(AI_POLL_INTERVAL, max(0.1, deadline - time.monotonic())))
                continue

        if status in ('FAILED', 'TIMED_OUT', 'ERROR', 'CANCELLED'):
            detail = result.get('error') or result.get('output') or status
            if isinstance(detail, (dict, list)):
                detail = json.dumps(detail, ensure_ascii=False)[:500]
            raise RuntimeError(f'AI 工作失敗（{status}）：{detail}')

        if status not in ('IN_QUEUE', 'IN_PROGRESS', 'RETRY'):
            print('runpod unknown status:', job_id, status, result)

        time.sleep(min(AI_POLL_INTERVAL, max(0.1, deadline - time.monotonic())))

    _runpod_cancel(job_id)
    raise TimeoutError(f'AI 工作等候逾時（最後狀態：{last_status}）')


@app.route('/')
def home():
    return send_file('index.html')


@app.route('/media/catalog/<path:filename>')
def catalog_image(filename):
    if not USE_SUPABASE or not valid_asset_key(filename):
        return '', 404
    try:
        storage = file_bucket(sys.modules[__name__], private=False)
        if uses_r2():
            raw, mime = storage.read(filename)
        else:
            raw = storage.download(filename)
            from PIL import Image
            with Image.open(BytesIO(raw)) as image:
                mime = Image.MIME.get(image.format, '')
    except Exception as exc:
        status = getattr(exc, 'response', {}).get('ResponseMetadata', {}).get('HTTPStatusCode')
        if status != 404:
            app.logger.warning('Catalog image read failed: %s', type(exc).__name__)
        return '', 404 if status == 404 else 503
    if mime not in ('image/png', 'image/jpeg', 'image/webp'):
        return '', 415
    response = send_file(BytesIO(raw), mimetype=mime, max_age=3600, etag=hashlib.sha256(raw).hexdigest())
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.route('/api/health')
def api_health():
    ai_ready = bool((AI_REMOVE_PROVIDER in ('runpod', 'auto') and AI_ENABLED) or
                    (AI_REMOVE_PROVIDER in ('koukoutu', 'auto') and KOUKOUTU_API_KEY and requests))
    return no_cache_json({
        'status': 'success',
        'persistence': 'postgres' if POSTGRES_MODE else ('supabase' if USE_SUPABASE else 'local'),
        'checkout_paused': os.environ.get('FAN_CUTOVER_PAUSE', '').strip() == '1',
        'ai_background_removal': ai_ready,
        'ai_provider': ('self-hosted-runpod' if AI_REMOVE_PROVIDER == 'runpod' else AI_REMOVE_PROVIDER) if ai_ready else 'not-configured',
        'ai_model': (AI_MODEL_NAME if AI_REMOVE_PROVIDER == 'runpod' else 'background-removal') if ai_ready else '',
        'ai_queue_mode': 'async-poll' if ai_ready else '',
        'ai_timeout_seconds': AI_REMOVE_BG_TIMEOUT if ai_ready else 0,
    })


@app.route('/api/shop_data', methods=['GET'])
def get_shop_data():
    data, version = cloud_get_json_versioned('shop_data', DATA_FILE, DEFAULT_SHOP_DATA)
    return no_cache_json({'status': 'success', 'data': data, 'version': version})


@app.route('/api/assets', methods=['GET'])
def get_assets():
    data, version = cloud_get_json_versioned('assets', ASSETS_FILE, DEFAULT_ASSETS)
    return no_cache_json({'status': 'success', 'data': data, 'version': version})


@app.route('/api/templates', methods=['GET'])
def get_templates():
    data, version = cloud_get_json_versioned('templates', TEMPLATES_FILE, DEFAULT_TEMPLATES)
    return no_cache_json({'status': 'success', 'data': data, 'version': version})


@app.route('/api/ai/remove-background', methods=['POST'])
def ai_remove_background():
    mode = request.form.get('mode', 'general')
    if mode not in ('general', 'stamp'):
        return no_cache_json({'status':'error','code':'AI_INVALID_MODE','msg':'不支援的 AI 摳圖模式'}, 400)
    if AI_REMOVE_PROVIDER not in ('runpod', 'koukoutu', 'auto'):
        return no_cache_json({'status':'error','code':'AI_NOT_CONFIGURED','msg':'AI provider 設定無效'}, 503)
    if not ((AI_REMOVE_PROVIDER in ('runpod', 'auto') and AI_ENABLED) or
            (AI_REMOVE_PROVIDER in ('koukoutu', 'auto') and KOUKOUTU_API_KEY and requests)):
        return no_cache_json({
            'status':'error',
            'code':'AI_NOT_CONFIGURED',
            'msg':'本福丸自架 AI 尚未連線，請先設定 RUNPOD_ENDPOINT_ID 與 RUNPOD_API_KEY'
        }, 503)

    image = request.files.get('image')
    if not image or not image.filename:
        return no_cache_json({'status':'error','msg':'沒有收到圖片'}, 400)

    mime = (image.mimetype or '').lower()
    if mime not in ('image/png','image/jpeg','image/webp'):
        return no_cache_json({'status':'error','msg':'AI 去背只接受 PNG / JPG / WEBP'}, 400)

    raw = image.read()
    if not raw:
        return no_cache_json({'status':'error','msg':'圖片內容是空的'}, 400)
    if len(raw) > AI_MAX_INPUT_BYTES:
        return no_cache_json({'status':'error','msg':'AI 處理圖片需小於 6MB，請重新選擇圖片'}, 400)

    if AI_REMOVE_PROVIDER != 'runpod':
        import sys
        from ai_remove_provider import handle
        return handle(sys.modules[__name__], raw, mime, mode)
    if mode == 'stamp':
        return no_cache_json({'status':'error','code':'AI_MODE_NOT_AVAILABLE',
                              'msg':'印花摳圖尚未啟用，請先使用自動去背或點選摳圖'}, 503)

    try:
        import security_perf as security_module
        quota_reservation = AI_QUOTA.reserve(security_module._cid(), security_module._ip())
    except AiQuotaRejected as exc:
        return no_cache_json({'status':'error','code':exc.code,'msg':str(exc)}, 429)
    except AiQuotaUnavailable as exc:
        print('AI quota reserve unavailable:', repr(exc), flush=True)
        return no_cache_json({
            'status':'error', 'code':'AI_QUOTA_UNAVAILABLE', 'msg':QUOTA_UNAVAILABLE_MESSAGE,
        }, 503)

    job_id = ''
    quota_counted = False
    started = time.monotonic()
    try:
        payload = {
            'input': {
                'image_base64': base64.b64encode(raw).decode('ascii'),
                'mime_type': mime,
                'max_output_edge': 1800,
            }
        }
        try:
            job_id, _ = _runpod_submit(payload)
        except Exception:
            try:
                AI_QUOTA.release(quota_reservation)
            except AiQuotaUnavailable as quota_exc:
                print('AI quota release unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({
                    'status':'error', 'code':'AI_QUOTA_UNAVAILABLE', 'msg':QUOTA_UNAVAILABLE_MESSAGE,
                }, 503)
            raise

        try:
            AI_QUOTA.mark_submitted(quota_reservation, job_id)
            quota_counted = True
        except AiQuotaUnavailable as exc:
            print('AI quota submit mark unavailable:', repr(exc), flush=True)
            _runpod_cancel(job_id)
            return no_cache_json({
                'status':'error', 'code':'AI_QUOTA_UNAVAILABLE', 'msg':QUOTA_UNAVAILABLE_MESSAGE,
            }, 503)

        deadline = started + AI_REMOVE_BG_TIMEOUT
        result, retried = _runpod_wait_for_result(job_id, deadline)

        output = result.get('output') or {}
        if not isinstance(output, dict):
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_BAD_OUTPUT','msg':'自架 AI 沒有回傳有效結果'}, 502)
        if output.get('status') == 'error':
            detail = output.get('error') or 'unknown error'
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_WORKER_ERROR','msg':f'自架 AI 失敗：{detail}'}, 502)

        encoded = output.get('image_base64') or ''
        if not encoded:
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_EMPTY_OUTPUT','msg':'自架 AI 沒有回傳去背圖片'}, 502)
        try:
            png = base64.b64decode(encoded, validate=True)
        except Exception:
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_BAD_IMAGE_DATA','msg':'自架 AI 圖片資料無法解析'}, 502)
        if not png.startswith(b'\x89PNG\r\n\x1a\n'):
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_NOT_PNG','msg':'自架 AI 回傳的不是 PNG'}, 502)
        if len(png) > 14 * 1024 * 1024:
            AI_QUOTA.finish(quota_reservation, 'FAILED')
            quota_counted = False
            return no_cache_json({'status':'error','code':'AI_OUTPUT_TOO_LARGE','msg':'自架 AI 回傳圖片過大'}, 502)

        AI_QUOTA.finish(quota_reservation, 'COMPLETED')
        quota_counted = False
        resp = Response(png, mimetype='image/png')
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['X-AI-Provider'] = 'self-hosted-runpod'
        resp.headers['X-AI-Model'] = str(output.get('model') or AI_MODEL_NAME)[:120]
        resp.headers['X-AI-Job-ID'] = job_id[:120]
        resp.headers['X-AI-Retried'] = '1' if retried else '0'
        if result.get('delayTime') is not None:
            resp.headers['X-AI-Delay-Ms'] = str(result.get('delayTime'))[:30]
        if result.get('executionTime') is not None:
            resp.headers['X-AI-Execution-Ms'] = str(result.get('executionTime'))[:30]
        return resp
    except TimeoutError as exc:
        if quota_counted:
            try:
                AI_QUOTA.finish(quota_reservation, 'FAILED')
            except AiQuotaUnavailable as quota_exc:
                print('AI quota finish unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
        return no_cache_json({
            'status':'error',
            'code':'AI_TIMEOUT',
            'job_id': job_id,
            'msg':'AI 啟動或排隊時間較久，本次已停止以避免一直計費，請再試一次',
            'detail':str(exc)[:300]
        }, 504)
    except requests.Timeout:
        _runpod_cancel(job_id)
        if quota_counted:
            try:
                AI_QUOTA.finish(quota_reservation, 'FAILED')
            except AiQuotaUnavailable as quota_exc:
                print('AI quota finish unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
        return no_cache_json({'status':'error','code':'AI_NETWORK_TIMEOUT','msg':'AI 連線暫時逾時，請再試一次'}, 504)
    except requests.RequestException as exc:
        _runpod_cancel(job_id)
        if quota_counted:
            try:
                AI_QUOTA.finish(quota_reservation, 'FAILED')
            except AiQuotaUnavailable as quota_exc:
                print('AI quota finish unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
        return no_cache_json({'status':'error','code':'AI_NETWORK_ERROR','msg':f'自架 AI 連線失敗：{exc}'}, 502)
    except AiQuotaUnavailable as exc:
        print('AI quota lifecycle unavailable:', repr(exc), flush=True)
        if job_id:
            _runpod_cancel(job_id)
        return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
    except RuntimeError as exc:
        if quota_counted:
            try:
                AI_QUOTA.finish(quota_reservation, 'FAILED')
            except AiQuotaUnavailable as quota_exc:
                print('AI quota finish unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
        return no_cache_json({'status':'error','code':'AI_JOB_ERROR','job_id':job_id,'msg':str(exc)}, 502)
    except Exception as exc:
        _runpod_cancel(job_id)
        if quota_counted:
            try:
                AI_QUOTA.finish(quota_reservation, 'FAILED')
            except AiQuotaUnavailable as quota_exc:
                print('AI quota finish unavailable:', repr(quota_exc), flush=True)
                return no_cache_json({'status':'error','code':'AI_QUOTA_UNAVAILABLE','msg':QUOTA_UNAVAILABLE_MESSAGE}, 503)
        print('ai_remove_background unexpected error:', repr(exc))
        return no_cache_json({'status':'error','code':'AI_UNKNOWN_ERROR','msg':'AI 去背發生未預期錯誤，請再試一次'}, 500)


@app.route('/api/create_order', methods=['POST'])
def create_order():
    print_path = None
    mockup_path = None
    source_paths = []
    committed = False
    original_design = None
    cleanup_record = None
    order_id = None
    db_write_started = False
    db_write_uncertain = False
    prepared = getattr(g, 'prepared_checkout', None)
    try:
        data = request.get_json(silent=True) or {}
        original_design = data.get('design_json')
        model_id = str(data.get('model_id') or '')
        style_id = str(data.get('style_id') or '')
        if not model_id or not style_id:
            raise ValueError('缺少手機型號或手機殼款式')

        shop = getattr(g, 'commerce_shop', None) or cloud_get_json('shop_data', DATA_FILE, DEFAULT_SHOP_DATA)
        model = next((m for m in shop.get('models', []) if str(m.get('id')) == model_id and m.get('status', True)), None)
        style = next((s for s in shop.get('styles', []) if str(s.get('id')) == style_id and s.get('status', True)), None)
        if not model or not style:
            raise ValueError('手機型號或手機殼款式不存在/已停用')

        unit_price = int(style.get('price') or 390)
        if unit_price <= 0:
            raise ValueError('商品售價設定錯誤')
        quantity = max(1, min(99, int(data.get('quantity') or 1)))
        total = unit_price * quantity
        customer_name = str(data.get('customer_name') or '').strip()
        if not customer_name:
            raise ValueError('請填寫貴姓')
        payment_method = str(data.get('payment_method') or '現金')
        if payment_method not in ('現金', 'LINE Pay'):
            raise ValueError('付款方式錯誤')

        from checkout_preparation import archive_design, artifact_paths, verify_production_png
        order_id = prepared['order'] if prepared else f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        timestamp = int(time.time())
        if prepared:
            print_path, mockup_path = artifact_paths(sys.modules[__name__], order_id)
            design_json = prepared['design']
        else:
            print_raw = decode_png_data_url(data.get('print_file'))
            mockup_raw = decode_png_data_url(data.get('mockup_file'))
            from design_sources import cleanup_plan
            cleanup_record = cleanup_plan(sys.modules[__name__], order_id)
            print_path, mockup_path = artifact_paths(sys.modules[__name__], order_id)
            upload_private_bytes(f'orders/{order_id}/print.png', print_raw)
            upload_private_bytes(f'orders/{order_id}/preview.png', mockup_raw)
            design_json = archive_design(sys.modules[__name__], original_design, order_id, model, style_id, source_paths)
            verify_production_png(print_raw, design_json)
        order_payload = {
            'id': order_id,
            'customer_name': customer_name,
            'payment_method': payment_method,
            'model_id': model_id,
            'model_name': model.get('name') or data.get('model_name') or '',
            'style_id': style_id,
            'style_name': style.get('name') or data.get('style_name') or '',
            'unit_price': unit_price,
            'quantity': quantity,
            'total': total,
            'status': '待處理',
            'design_json': design_json,
            'print_path': print_path,
            'mockup_path': mockup_path,
            'created_at_unix': timestamp,
        }

        if 'commerce' in globals():
            if getattr(g, '_bf_order_color', ''):
                order_payload['style_name'] += '・' + g._bf_order_color
            db_write_started = USE_SUPABASE
            result = commerce.create(order_payload)
            committed = result['order_id'] == order_id
            if not prepared and result['order_id'] != order_id:
                delete_private_path(print_path)
                delete_private_path(mockup_path)
                for source_path in source_paths:
                    delete_private_path(source_path)
            return no_cache_json(result)

        if USE_SUPABASE:
            try:
                db_write_started = True
                SUPABASE.table('orders').insert(order_payload).execute()
            except Exception:
                raise
        else:
            local_info = {
                'order_id': order_id,
                'model': order_payload['model_name'],
                'style': order_payload['style_name'],
                'price': unit_price,
                'quantity': quantity,
                'total': total,
                'customer_name': customer_name,
                'customer_phone': '未提供',
                'address': '現場取件',
                'payment_method': payment_method,
                'status': '待處理',
                'time': timestamp,
                'design_json': design_json,
                'print_url': f'/orders/{print_path}',
                'mockup_url': f'/orders/{mockup_path}',
            }
            local_save_json(os.path.join(SAVE_DIR, f'{order_id}_info.json'), local_info)

        committed = True
        return no_cache_json({'status':'success','order_id':order_id,'total':total,'msg':'訂單建立成功'})
    except CommerceError:
        raise
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 400)
    except Exception as exc:
        db_write_uncertain = db_write_started
        app.logger.exception('create_order error')
        return no_cache_json({'status':'error','msg':f'訂單建立失敗：{exc}'}, 500)
    finally:
        if not prepared and not committed:
            try:
                from design_sources import existing_order
                found = existing_order(sys.modules[__name__],order_id) if order_id else None
                if found:
                    committed = True
                elif db_write_uncertain:
                    # A timed-out RPC may still commit after this read. The
                    # durable janitor waits for expiration before proving absence.
                    app.logger.warning('cloud commit result uncertain; deferred private cleanup')
                else:
                    cleaned = all([delete_private_path(path) for path in set([print_path, mockup_path, *source_paths])])
                    if cleaned:delete_private_path(cleanup_record)
            except Exception:
                app.logger.warning('order cleanup deferred until commit status can be verified')
        if committed and cleanup_record:delete_private_path(cleanup_record)
        if 'commerce' not in globals():
            from design_sources import release
            release(sys.modules[__name__], original_design)


@app.route('/api/admin/get_orders', methods=['GET'])
def admin_get_orders():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error','msg':'未登入'}, 401)
    try:
        def number(name, default, low, high):
            try:
                value = int(request.args.get(name, default))
            except (TypeError, ValueError):
                value = default
            return max(low, min(high, value))

        limit = number('limit', 50, 1, 200)
        offset = number('offset', 0, 0, 10000000)
        # A fixed upper bound keeps new orders from shifting an open page.
        before = number('before', int(time.time()), 0, 9999999999)
        q = str(request.args.get('q') or '').strip()[:100]
        status = str(request.args.get('status') or '').strip()
        order_id_filter = str(request.args.get('order_id') or '').strip()
        if status and status not in ('待處理', '製作中', '待列印', '列印中', '已完成', '作廢'):
            return no_cache_json({'status':'error','msg':'訂單狀態無效'}, 400)
        if order_id_filter and not re.fullmatch(r'[A-Za-z0-9-]{1,100}', order_id_filter):
            return no_cache_json({'status':'error','msg':'訂單編號格式錯誤'}, 400)
        def day_start(name):
            value = request.args.get(name) or ''
            if not value:
                return None
            try:
                day = datetime.strptime(value, '%Y-%m-%d').date()
                return int(datetime(day.year, day.month, day.day, tzinfo=ZoneInfo('Asia/Taipei')).timestamp())
            except ValueError:
                raise ValueError('日期格式須為 YYYY-MM-DD')
        start = day_start('date_from')
        end_day = request.args.get('date_to') or ''
        end = day_start('date_to')
        if end is not None:
            end_date = datetime.strptime(end_day, '%Y-%m-%d').date() + timedelta(days=1)
            end = int(datetime(end_date.year, end_date.month, end_date.day, tzinfo=ZoneInfo('Asia/Taipei')).timestamp())
        if start is not None and end is not None and start >= end:
            return no_cache_json({'status':'error','msg':'日期範圍無效'}, 400)

        def matches(row):
            stamp = int(row.get('created_at_unix') or row.get('time') or 0)
            if stamp > before or (start is not None and stamp < start) or (end is not None and stamp >= end):
                return False
            if status and (row.get('status') or '待處理') != status:
                return False
            if order_id_filter and str(row.get('id') or row.get('order_id') or '') != order_id_filter:
                return False
            if q and q.casefold() not in ' '.join(str(row.get(k) or '') for k in
                    ('id', 'order_id', 'customer_name', 'model_name', 'model', 'style_name', 'style', 'payment_method', 'status')).casefold():
                return False
            return True

        if USE_SUPABASE:
            fields = 'id,customer_name,payment_method,model_name,style_name,unit_price,quantity,total,status,print_path,mockup_path,created_at_unix,remake_source_id'
            query_builder = SUPABASE.table('orders').select(fields).lte('created_at_unix', before)
            if start is not None:
                query_builder = query_builder.gte('created_at_unix', start)
            if end is not None:
                query_builder = query_builder.lt('created_at_unix', end)
            if status:
                query_builder = query_builder.eq('status', status)
            if order_id_filter:
                query_builder = query_builder.eq('id', order_id_filter)
            if q:
                # PostgREST OR syntax is not a parameterized text expression.
                # Reject structural metacharacters instead of interpolating them.
                if re.search(r'[,().%*]', q):
                    return no_cache_json({'status':'error','msg':'搜尋文字含不支援的符號'}, 400)
                needle = q.replace('\\', '\\\\').replace('_', '\\_')
                query_builder = query_builder.or_(','.join(
                    f'{field}.ilike.%{needle}%' for field in
                    ('id', 'customer_name', 'model_name', 'style_name', 'payment_method', 'status')))
            rows = (query_builder.order('created_at_unix', desc=True).order('id', desc=True)
                    .range(offset, offset + limit).execute().data or [])
            has_more = len(rows) > limit
            rows = rows[:limit]
            orders = []
            for row in rows:
                order_id = str(row.get('id') or '')
                print_path = row.get('print_path') or ''
                mockup_path = row.get('mockup_path') or ''
                orders.append({
                    'order_id': order_id,
                    'customer_name': row.get('customer_name'),
                    'model': row.get('model_name'),
                    'style': row.get('style_name'),
                    'price': row.get('unit_price'),
                    'quantity': row.get('quantity'),
                    'total': row.get('total'),
                    'payment_method': row.get('payment_method'),
                    'status': row.get('status'),
                    'remake_source_id': row.get('remake_source_id'),
                    'time': row.get('created_at_unix'),
                    'has_print': bool(print_path),
                    'has_mockup': bool(mockup_path),
                    'print_url': url_for('admin_order_file', order_id=order_id, kind='print') if print_path else '',
                    'mockup_url': url_for('admin_order_file', order_id=order_id, kind='preview') if mockup_path else '',
                })
            return no_cache_json({'status':'success','data':orders,'limit':limit,'offset':offset,
                                  'before':before,'has_more':has_more,'next_offset':offset+len(orders)})

        if 'commerce' in globals():
            rows = [row for row in commerce.store.local_orders() if matches(row)]
            rows.sort(key=lambda row: (int(row.get('created_at_unix') or 0), str(row.get('id') or '')), reverse=True)
            page = rows[offset:offset+limit+1]
            has_more = len(page) > limit
            orders = []
            for row in page[:limit]:
                remake = row.get('remake_source_id')
                orders.append(dict(order_id=row['id'], customer_name=row.get('customer_name'),
                    model=row.get('model_name'), style=row.get('style_name'), price=row.get('unit_price'),
                    quantity=row.get('quantity'), total=row.get('total'), payment_method=row.get('payment_method'),
                    status=row.get('status'), time=row.get('created_at_unix'), remake_source_id=remake,
                    has_print=bool(row.get('print_path')), has_mockup=bool(row.get('mockup_path')),
                    print_url=(url_for('admin_order_file',order_id=row['id'],kind='print') if remake else '/orders/' + row['print_path']) if row.get('print_path') else '',
                    mockup_url=(url_for('admin_order_file',order_id=row['id'],kind='preview') if remake else '/orders/' + row['mockup_path']) if row.get('mockup_path') else ''))
            return no_cache_json(dict(status='success', data=orders, limit=limit, offset=offset,
                                      before=before, has_more=has_more, next_offset=offset+len(orders)))

        orders = []
        for filename in os.listdir(SAVE_DIR):
            if filename.endswith('_info.json'):
                try:
                    info = local_load_json(os.path.join(SAVE_DIR, filename), {})
                    info.pop('design_json', None)
                    if matches(info):
                        orders.append(info)
                except Exception as exc:
                    print('order read warning:', filename, exc)
        orders.sort(key=lambda x: x.get('time', 0), reverse=True)
        page = orders[offset:offset+limit+1]
        return no_cache_json({'status':'success','data':page[:limit], 'limit':limit, 'offset':offset,
                              'before':before, 'has_more':len(page)>limit, 'next_offset':offset+min(len(page),limit)})
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 400)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/api/admin/order_file/<order_id>/<kind>', methods=['GET'])
def admin_order_file(order_id, kind):
    if not session.get('logged_in'):
        return no_cache_json({'status':'error','msg':'未登入'}, 401)
    order_id = str(order_id or '').strip()
    if not order_id or any(ch not in '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-' for ch in order_id):
        return no_cache_json({'status':'error','msg':'訂單編號格式錯誤'}, 400)
    if kind not in ('preview', 'print'):
        return no_cache_json({'status':'error','msg':'圖片類型錯誤'}, 400)

    try:
        if order_id.startswith('MK-'):
            order = commerce.store.order(order_id)
            if not order or not order.get('remake_source_id'):
                return no_cache_json({'status':'error','msg':'找不到圖片'}, 404)
            from design_sources import read
            from pixel_extraction import preview as lightweight_preview
            print_path = order['print_path']
            preview_path = order.get('mockup_path')
            if kind == 'preview' and preview_path and preview_path != print_path:
                raw = read(sys.modules[__name__], preview_path)
            else:
                raw = read(sys.modules[__name__], print_path)
                if kind == 'preview':
                    raw = lightweight_preview(raw)
            response = Response(raw, mimetype='image/png')
            response.headers['Cache-Control'] = 'private, no-store'
            response.headers['X-Content-Type-Options'] = 'nosniff'
            return response
        if USE_SUPABASE:
            filename = 'preview.png' if kind == 'preview' else 'print.png'
            storage_path = f'orders/{order_id}/{filename}'
            raw = file_bucket(sys.modules[__name__], private=True).download(storage_path)
            if not raw:
                return no_cache_json({'status':'error','msg':'找不到圖片'}, 404)
            resp = Response(raw, mimetype='image/png')
            resp.headers['Cache-Control'] = 'private, max-age=300'
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            if kind == 'print':
                resp.headers['Content-Disposition'] = f'attachment; filename="{order_id}-print.png"'
            else:
                resp.headers['Content-Disposition'] = f'inline; filename="{order_id}-preview.png"'
            return resp

        suffix = '_print.png' if kind == 'print' else '_preview.png'
        candidates = [name for name in os.listdir(SAVE_DIR) if order_id in name and name.endswith(suffix)]
        if not candidates:
            return no_cache_json({'status':'error','msg':'找不到圖片'}, 404)
        return send_from_directory(SAVE_DIR, candidates[0], as_attachment=(kind == 'print'))
    except Exception as exc:
        print('admin_order_file error:', order_id, kind, repr(exc))
        return no_cache_json({'status':'error','msg':f'圖片讀取失敗：{exc}'}, 404)


@app.route('/admin/orders-fast')
def admin_orders_fast():
    if not session.get('logged_in'):
        return redirect(url_for('login_page'))
    return '''<!doctype html>
<html lang="zh-TW"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>快速訂單檢查｜本福丸訂製</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#fff8fb;color:#342d31;font-family:-apple-system,BlinkMacSystemFont,"PingFang TC",sans-serif}.wrap{max-width:1100px;margin:auto;padding:18px}.head{display:flex;gap:10px;align-items:center;justify-content:space-between;position:sticky;top:0;background:rgba(255,248,251,.95);padding:10px 0 14px;z-index:3}.head h1{font-size:20px;margin:0}.actions{display:flex;gap:8px}.btn{border:0;border-radius:999px;padding:10px 15px;background:#ff789e;color:#fff;font-weight:800;text-decoration:none;cursor:pointer}.btn.alt{background:#fff;color:#e85d88;border:1px solid #efb5c7}.hint{font-size:12px;color:#8d8187;margin:2px 0 14px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}.card{background:#fff;border:1px solid #f3dfe6;border-radius:18px;padding:13px;box-shadow:0 7px 22px rgba(180,80,115,.06)}.meta{font-size:12px;color:#8d8187;line-height:1.6}.id{font-weight:900;font-size:13px;word-break:break-all}.preview{height:240px;background:#f8f5f6;border-radius:14px;margin:10px 0;display:grid;place-items:center;overflow:hidden}.preview img{width:100%;height:100%;object-fit:contain}.ok{color:#29a365;font-weight:900}.bad{color:#d94d61;font-weight:900}.status{display:flex;justify-content:space-between;align-items:center;gap:8px}.empty{padding:50px;text-align:center;color:#999}.loading{padding:40px;text-align:center;color:#999}@media(max-width:560px){.wrap{padding:12px}.preview{height:210px}.head h1{font-size:17px}}
</style></head><body><div class="wrap"><div class="head"><h1>快速訂單檢查</h1><div class="actions"><a class="btn alt" href="/admin">完整後台</a><button class="btn" onclick="loadOrders()">重新整理</button></div></div><div class="hint">這頁只讀最近 50 筆訂單，不載入模板、貼紙庫、Fabric 編輯器；用來快速確認預覽圖與生產圖有沒有成功進來。</div><div id="list" class="loading">讀取訂單中…</div></div>
<script>
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function loadOrders(){const box=document.getElementById('list');box.className='loading';box.innerHTML='讀取訂單中…';try{const r=await fetch('/api/admin/get_orders?limit=50&ts='+Date.now(),{cache:'no-store'});const j=await r.json();if(!r.ok||j.status!=='success')throw new Error(j.msg||'讀取失敗');const rows=j.data||[];if(!rows.length){box.className='empty';box.textContent='目前沒有訂單';return}box.className='grid';box.innerHTML=rows.map(o=>`<div class="card"><div class="id">${esc(o.order_id)}</div><div class="meta">${esc(o.customer_name||'')}｜${esc(o.model||'')}｜${esc(o.style||'')}<br>${esc(o.payment_method||'')}・${Number(o.quantity||1)} 件・NT$ ${Number(o.total||0).toLocaleString()}</div><div class="preview">${o.mockup_url?`<img loading="lazy" src="${esc(o.mockup_url)}" onerror="this.parentNode.innerHTML='<span class=bad>預覽圖讀取失敗</span>'">`:'<span class=bad>沒有預覽圖路徑</span>'}</div><div class="status"><span class="${o.has_print?'ok':'bad'}">${o.has_print?'✓ 生產圖已入庫':'✕ 無生產圖'}</span>${o.print_url?`<a class="btn alt" href="${esc(o.print_url)}">下載生產圖</a>`:''}</div></div>`).join('')}catch(e){box.className='empty';box.innerHTML='<span class="bad">'+esc(e.message||'讀取失敗')+'</span>'}}
loadOrders();
</script></body></html>'''


@app.route('/admin')
def admin_page():
    if not session.get('logged_in'):
        return redirect(url_for('login_page'))
    return send_file('admin.html')


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    if request.method == 'POST':
        if not production_admin_password_ready():
            return (
                '管理員密碼尚未安全設定，請先在正式環境設定至少 12 字元的 ADMIN_PASSWORD。',
                503,
            )
        if request.form.get('password') == ADMIN_PASSWORD:
            session['logged_in'] = True
            return redirect(url_for('admin_page'))
        return '密碼錯誤', 401
    return '''
        <body style="display:flex;justify-content:center;align-items:center;height:100vh;background:#fff5f7;font-family:-apple-system,BlinkMacSystemFont,'PingFang TC',sans-serif;">
          <form method="POST" style="background:white;padding:40px;border-radius:20px;box-shadow:0 12px 35px rgba(255,111,154,.15);text-align:center;">
            <h2 style="color:#ff6f9a;margin-top:0;">本福丸訂製 - 管理後台</h2>
            <input type="password" name="password" placeholder="請輸入密碼" style="padding:13px;width:230px;margin-bottom:18px;border:1px solid #ffc5d7;border-radius:12px;outline:none;"><br>
            <button type="submit" style="background:#ff6f9a;color:white;border:none;padding:12px 34px;border-radius:999px;cursor:pointer;font-weight:bold;">登入</button>
          </form>
        </body>
    '''


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return redirect(url_for('login_page'))


@app.route('/api/admin/save_shop_data', methods=['POST'])
def admin_save_shop_data():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error'}, 401)
    try:
        payload = request.get_json(silent=True) or {}
        version = cloud_compare_and_swap_json('shop_data', DATA_FILE, payload.get('data'), payload.get('expected_version'))
        return no_cache_json({'status':'success','msg':'資料儲存成功','version':version})
    except StaleDataError as exc:
        return no_cache_json({'status':'error','code':exc.code,'msg':str(exc)}, exc.status)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/api/admin/save_templates', methods=['POST'])
def admin_save_templates():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error'}, 401)
    try:
        payload = request.get_json(silent=True) or {}
        from multilayer_templates import prepare_template
        document=payload.get('data')
        if isinstance(document,dict):
            images={}
            for template in document.get('templates',[]):prepare_template(sys.modules[__name__],template,images)
        version = cloud_compare_and_swap_json('templates', TEMPLATES_FILE, payload.get('data'), payload.get('expected_version'))
        return no_cache_json({'status':'success','msg':'模板儲存成功','version':version})
    except StaleDataError as exc:
        return no_cache_json({'status':'error','code':exc.code,'msg':str(exc)}, exc.status)
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)},400)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/api/admin/upload_image', methods=['POST'])
def admin_upload_image():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error'}, 401)
    try:
        file = request.files.get('file')
        upload_type = request.form.get('type', 'material')
        folder = 'templates' if upload_type == 'template' else ('stickers' if upload_type == 'sticker' else 'materials')
        url = upload_public_file(file, folder)
        return no_cache_json({'status':'success','url':url})
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 400)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/api/admin/batch_upload_stickers', methods=['POST'])
def admin_batch_upload_stickers():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error'}, 401)
    try:
        expected_version = request.form.get('expected_version')
        if not isinstance(expected_version, str) or not expected_version:
            raise StaleDataError()
        files = [f for f in request.files.getlist('files') if f and f.filename]
        if not files:
            raise ValueError('沒有選擇檔案')
        category = request.form.get('category', '全部') or '全部'
        assets, current_version = cloud_get_json_versioned('assets', ASSETS_FILE, DEFAULT_ASSETS)
        if current_version != expected_version:
            raise StaleDataError()
        uploaded = []
        for file in files:
            url = upload_public_file(file, 'stickers')
            item = {'id': f's_{uuid.uuid4().hex[:12]}', 'category': category, 'url': url}
            assets.setdefault('stickers', []).append(item)
            uploaded.append(item)
        cats = assets.setdefault('categories', ['全部'])
        if category not in cats:
            cats.append(category)
        version = cloud_compare_and_swap_json('assets', ASSETS_FILE, assets, expected_version)
        return no_cache_json({'status':'success','msg':f'成功批量上傳 {len(uploaded)} 張素材！','data':uploaded,'version':version})
    except StaleDataError as exc:
        return no_cache_json({'status':'error','code':exc.code,'msg':str(exc)}, exc.status)
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 400)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/api/admin/delete_sticker', methods=['POST'])
def admin_delete_sticker():
    if not session.get('logged_in'):
        return no_cache_json({'status':'error'}, 401)
    try:
        payload = request.get_json(silent=True) or {}
        sticker_id = payload.get('id')
        if not sticker_id:
            raise ValueError('缺少素材 ID')
        assets, version = cloud_get_json_versioned('assets', ASSETS_FILE, DEFAULT_ASSETS)
        assets['stickers'] = [s for s in assets.get('stickers', []) if s.get('id') != sticker_id]
        version = cloud_compare_and_swap_json('assets', ASSETS_FILE, assets, payload.get('expected_version'))
        return no_cache_json({'status':'success','msg':'素材已刪除','version':version})
    except StaleDataError as exc:
        return no_cache_json({'status':'error','code':exc.code,'msg':str(exc)}, exc.status)
    except ValueError as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 400)
    except Exception as exc:
        return no_cache_json({'status':'error','msg':str(exc)}, 500)


@app.route('/orders/<path:filename>')
def custom_static_orders(filename):
    if USE_SUPABASE:
        return 'Not available in cloud mode', 404
    if not session.get('logged_in'):
        return 'Not found', 404
    if not filename.lower().endswith(('.png','.jpg','.jpeg','.webp')):
        return 'Access denied', 403
    return send_from_directory(SAVE_DIR, filename)


from editable_sticker_admin import install as install_editable_sticker_admin
install_editable_sticker_admin(sys.modules[__name__])
from design_sources import install as install_design_sources
install_design_sources(sys.modules[__name__])
from checkout_preparation import install as install_checkout_preparation
install_checkout_preparation(sys.modules[__name__])
from order_designs import install as install_order_designs
install_order_designs(sys.modules[__name__])
from multilayer_templates import install as install_multilayer_templates
install_multilayer_templates(sys.modules[__name__])
from admin_ai_ab_test import install as install_admin_ai_ab_test
install_admin_ai_ab_test(sys.modules[__name__])

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)
