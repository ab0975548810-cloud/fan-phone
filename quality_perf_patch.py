"""Quality/performance patch for large template uploads and high-resolution order PNGs."""
import os
import uuid
from io import BytesIO
from object_storage import bucket as file_bucket

_INSTALLED = False


def install(app_module):
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    app = app_module.app
    # JSON orders contain base64 production + preview, while template uploads may be large phone originals.
    app.config['MAX_CONTENT_LENGTH'] = 96 * 1024 * 1024

    try:
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = 180_000_000
    except Exception:
        Image = None
        ImageOps = None

    original_upload = app_module.upload_public_file

    def _upload_bytes(raw, mime, folder, ext):
        name = f'{folder}/{uuid.uuid4().hex}.{ext}'
        if app_module.USE_SUPABASE:
            file_bucket(app_module, private=False).upload(
                name, raw, file_options={'content-type': mime}
            )
            return app_module._supabase_public_url(name)
        local_dir = app_module.STICKER_DIR if folder == 'stickers' else app_module.MATERIAL_DIR
        os.makedirs(local_dir, exist_ok=True)
        local_name = os.path.basename(name)
        with open(os.path.join(local_dir, local_name), 'wb') as f:
            f.write(raw)
        local_folder = 'stickers' if folder == 'stickers' else 'materials'
        return f'/static/{local_folder}/{local_name}'

    def _optimize_template(raw):
        if not Image:
            return raw, None, None
        with Image.open(BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w * h > 160_000_000:
                raise ValueError('圖片解析度過大，請使用 1.6 億畫素以下的圖片')
            has_alpha = 'A' in im.getbands() or 'transparency' in im.info
            # Template editing does not need the 12K phone original. 6000px preserves plenty of print detail.
            if max(w, h) > 6000:
                im.thumbnail((6000, 6000), Image.Resampling.LANCZOS)
            im = im.convert('RGBA' if has_alpha else 'RGB')
            q = 95
            out = BytesIO()
            im.save(out, format='WEBP', quality=q, method=4)
            while out.tell() > 16 * 1024 * 1024 and q > 80:
                q -= 3
                out = BytesIO()
                im.save(out, format='WEBP', quality=q, method=4)
            data = out.getvalue()
            if len(data) > 20 * 1024 * 1024:
                raise ValueError('圖片最佳化後仍過大，請換一張較小的原圖')
            return data, 'image/webp', 'webp'

    def upload_public_file(file_storage, folder):
        if not file_storage or not file_storage.filename:
            raise ValueError('沒有選擇檔案')
        mime = (file_storage.mimetype or '').lower()
        if mime not in ('image/png', 'image/jpeg', 'image/webp'):
            raise ValueError('只允許 PNG / JPG / WEBP 圖片')
        raw = file_storage.read()
        if not raw:
            raise ValueError('圖片內容是空的')
        if len(raw) > 75 * 1024 * 1024:
            raise ValueError('單張原圖需小於 75MB')

        if folder in ('template', 'templates'):
            from flask import request
            if request.form.get('source_contract') == 'multilayer-v1':
                # This asset is a canonical production source, not a preview.
                # Leave the legacy template optimization path unchanged.
                from editable_stickers import image_bytes
                image_bytes(raw)
                if mime != 'image/png' or not raw.startswith(b'\x89PNG\r\n\x1a\n') or len(raw)>10*1024*1024:
                    raise ValueError('多圖層原始素材需為 10MB 內 PNG')
                return _upload_bytes(raw,'image/png','templates','png')
            try:
                optimized, new_mime, new_ext = _optimize_template(raw)
                if optimized and new_mime and new_ext:
                    return _upload_bytes(optimized, new_mime, 'templates', new_ext)
            except ValueError:
                raise
            except Exception as exc:
                print('[QUALITY] template server optimization fallback:', repr(exc), flush=True)

        if len(raw) <= 10 * 1024 * 1024:
            try:
                file_storage.stream.seek(0)
                return original_upload(file_storage, folder)
            except Exception:
                pass

        if len(raw) > 32 * 1024 * 1024:
            raise ValueError('圖片需小於 32MB')
        ext = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}[mime]
        return _upload_bytes(raw, mime, folder, ext)

    def decode_png_data_url(value, max_bytes=45 * 1024 * 1024):
        import base64
        prefix = 'data:image/png;base64,'
        if not isinstance(value, str) or not value.startswith(prefix):
            raise ValueError('圖片資料格式錯誤')
        try:
            raw = base64.b64decode(value[len(prefix):], validate=True)
        except Exception:
            raise ValueError('圖片 Base64 無法解析')
        if len(raw) > max_bytes:
            raise ValueError('高畫質圖片超過 45MB，請縮小設計後再試')
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('圖片不是有效 PNG')
        return raw

    app_module.upload_public_file = upload_public_file
    app_module.decode_png_data_url = decode_png_data_url
    print('[QUALITY] 75MB template originals + 45MB production PNG enabled', flush=True)
