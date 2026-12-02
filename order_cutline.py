"""Resolve the storefront preview and print mask for a pixel repair."""
import base64
import hashlib
import io
import math

from PIL import Image, ImageChops, ImageFilter

from design_sources import read
from editable_stickers import image_bytes, public_image


GEOMETRY = ('width_mm', 'height_mm', 'left_mm', 'top_mm', 'angle')


def geometry_matches(geometry, size, profile):
    try:
        values = tuple(map(float, geometry))
        return (all(map(math.isfinite, values)) and all(
            value > 0 and abs(value * 720 / 25.4 - pixels) <= 1
            for value, pixels in zip(values[:2], size)
        ) and (profile is None or all(
            abs(value - float(profile[field])) <= .001
            for value, field in zip(values, GEOMETRY)
        )))
    except (KeyError, TypeError, ValueError):
        return False


def archived_paths(app, order, production):
    design = order.get('design_json')
    if not isinstance(design, dict):
        return None
    spec = design.get('production') or {}
    context = design.get('editorContext') or {}
    mask, preview = spec.get('maskPath'), context.get('previewPath')
    prefix = f'orders/{order["id"]}/sources/' if app.USE_SUPABASE else f'orders_{order["id"]}_sources_'
    if (design.get('modelId') != order.get('model_id') or design.get('styleId') != order.get('style_id')
            or not all(isinstance(path, str) and path.startswith(prefix) and '..' not in path and '\\' not in path
                       for path in (mask, preview))):
        return None
    geometry = (spec.get('printW'), spec.get('printH'), context.get('printX'),
                context.get('printY'), context.get('printAngle'))
    if geometry_matches(geometry, production['size'], production.get('profile')):
        return mask, preview


def display_png(image):
    image.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, 'PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode('ascii')


def guide_assets(mask_raw, preview_raw, source, art_alpha=None):
    image_bytes(mask_raw)
    image_bytes(preview_raw)
    with Image.open(io.BytesIO(mask_raw)) as mask, Image.open(io.BytesIO(preview_raw)) as preview:
        mask_pixels = mask.convert('RGBA')
        preview_pixels = preview.convert('RGBA')
    alpha = mask_pixels.getchannel('A')
    crop = alpha.getbbox()
    if not crop or alpha.getextrema()[0] != 0 or not preview_pixels.getchannel('A').getbbox():
        raise ValueError('商品預覽或刀圖的透明範圍無效')
    if art_alpha is not None:
        # Render in the same alpha crop as the storefront. Tolerate two pixels
        # of resampling at 720 DPI. The selected mask grants no print authority.
        allowed = alpha.crop(crop).resize(art_alpha.size, Image.Resampling.BILINEAR)
        allowed = allowed.point(lambda n: 255 if n else 0).filter(ImageFilter.MaxFilter(5))
        if ImageChops.multiply(art_alpha, ImageChops.invert(allowed)).getbbox():
            raise ValueError('原圖透明範圍與商品刀圖不符')
    left, top, right, bottom = crop
    return {'source': source, 'preview': display_png(preview_pixels), 'mask': display_png(mask_pixels),
            'crop': [left / alpha.width, top / alpha.height,
                     (right - left) / alpha.width, (bottom - top) / alpha.height]}


def product_guide(app, order_id, production):
    from pixel_order_designs import historical_profile, png
    from print_center import _complete_model_style_profile

    order = app.commerce.store.order(order_id)
    while order and order.get('remake_source_id'):
        order = app.commerce.store.order(order['remake_source_id'])
    if not order:
        return None, '找不到原訂單的商品資料'
    paths = archived_paths(app, order, production)
    if paths:
        try:
            mask, preview = (read(app, path) for path in paths)
            return guide_assets(mask, preview, 'archive'), ''
        except Exception:
            app.app.logger.warning('Archived order guide could not be decoded; checking catalog assets')

    shop = app.cloud_get_json('shop_data', app.DATA_FILE, app.DEFAULT_SHOP_DATA)
    model = next((m for m in shop['models'] if m['id'] == order['model_id']), None)
    profile = _complete_model_style_profile(model, order['style_id'])
    if not profile:
        return None, '此訂單的型號與款式缺少商品預覽或刀圖'
    try:
        raw = read(app, production['basePath'])
        if hashlib.sha256(raw).hexdigest() != production['baseSha']:
            return None, '原生產圖無法核對，無法對位商品預覽'
        image = png(raw, production['size'], dpi=True)
        historical = historical_profile(app, order, raw, image.size)
        setting_names = ('print_w', 'print_h', 'print_x', 'print_y', 'print_angle')
        if not historical or not geometry_matches((profile.get(k) for k in setting_names), image.size, historical):
            return None, '商品設定與歷史列印尺寸、座標或方向無法核對'
        mask = public_image(app, profile['print_line_img'])
        preview = public_image(app, profile['preview_mask_img'])
        return guide_assets(mask, preview, 'catalog', image.getchannel('A')), ''
    except ValueError as error:
        message = str(error)
        if message == '原圖透明範圍與商品刀圖不符':
            return None, message
        return None, '商品預覽或刀圖無法驗證'
    except Exception:
        app.app.logger.warning('Order guide assets could not be read from catalog storage')
        return None, '商品預覽或刀圖無法讀取'
