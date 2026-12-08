"""Resolve the storefront preview and print mask for a pixel repair."""
import base64
import hashlib
import io
import math

from PIL import Image, ImageChops, ImageFilter

from design_sources import read
from editable_stickers import image_bytes, public_image
from catalog_products import product_type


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


def archived_paths(app, order, production=None):
    design = order.get('design_json')
    if not isinstance(design, dict):
        return None
    spec = design.get('production') or {}
    context = design.get('editorContext') or {}
    mask, preview = spec.get('maskPath'), context.get('previewPath')
    if design.get('modelId') != order.get('model_id') or design.get('styleId') != order.get('style_id'):
        return None
    prefix = f'orders/{order["id"]}/sources/' if app.USE_SUPABASE else f'orders_{order["id"]}_sources_'
    if not all(isinstance(path, str) and path.startswith(prefix) and '..' not in path and '\\' not in path
               for path in (mask, preview)):
        return None
    geometry = (spec.get('printW'), spec.get('printH'), context.get('printX'),
                context.get('printY'), context.get('printAngle'))
    if production is None or geometry_matches(geometry, production['size'], production.get('profile')):
        return mask, preview


def display_png(image):
    image.thumbnail((1560, 1560), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, 'PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode('ascii')


def product_images(mask_raw, preview_raw, art_alpha=None):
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
    return mask_pixels, preview_pixels, crop


def guide_assets(mask_raw, preview_raw, source, art_alpha=None):
    mask, preview, (left, top, right, bottom) = product_images(mask_raw, preview_raw, art_alpha)
    return {'source': source, 'preview': display_png(preview), 'mask': display_png(mask),
            'maskFrame': [mask.width, mask.height],
            'crop': [left / mask.width, top / mask.height,
                     (right - left) / mask.width, (bottom - top) / mask.height]}


def render_pixel_mockup(raw, product, max_edge=1200):
    from pixel_extraction import preview as thumbnail
    if not product or product['productType'] == 'camera_film':
        # The storefront's legacy film card uses the print-derived thumbnail.
        return thumbnail(raw, max_edge)
    mask, preview, crop = product_images(product['mask'], product['preview'])
    frame = mask.getchannel('A')
    frame.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    scale_x, scale_y = frame.width / mask.width, frame.height / mask.height
    left, top, right, bottom = crop
    left, right = round(left * scale_x), round(right * scale_x)
    top, bottom = round(top * scale_y), round(bottom * scale_y)
    with Image.open(io.BytesIO(raw)) as output:
        design = output.resize((max(1, right - left), max(1, bottom - top)), Image.Resampling.LANCZOS)
    mockup = Image.new('RGBA', frame.size, '#f8f8f8')
    mockup.alpha_composite(design, (left, top))
    mockup.putalpha(frame)
    mockup.alpha_composite(preview.resize(frame.size, Image.Resampling.LANCZOS))
    buffer = io.BytesIO()
    mockup.save(buffer, 'PNG', compress_level=3)
    return buffer.getvalue()


def catalog_archives(app, order, older):
    """Same-SKU snapshots on each side of the original order date."""
    created = order.get('created_at_unix')
    if not created:
        return []
    if not app.USE_SUPABASE:
        return sorted((row for row in app.commerce.store.local_orders()
                       if row.get('model_id') == order['model_id'] and row.get('style_id') == order['style_id']
                       and not row.get('remake_source_id') and row.get('created_at_unix')
                       and (row['created_at_unix'] < created if older else row['created_at_unix'] > created)),
                      key=lambda row:row['created_at_unix'], reverse=older)[:24]
    query = (app.SUPABASE.table('orders').select('id,model_id,style_id,design_json,created_at_unix')
             .eq('model_id', order['model_id']).eq('style_id', order['style_id']).is_('remake_source_id','null'))
    if older:
        query = query.lt('created_at_unix', created)
    else:
        query = query.gt('created_at_unix', created)
    return query.order('created_at_unix', desc=older).limit(24).execute().data or []


def corroborated_catalog(app, order, production, mask, preview):
    for older in (True, False):
        # Stop at the closest known snapshot. A changed historical snapshot
        # cannot be ignored in favor of a more distant matching one.
        neighbor = next((row for row in catalog_archives(app, order, older)
                         if archived_paths(app, row)), None)
        paths = archived_paths(app, neighbor, production) if neighbor else None
        if not paths or read(app, paths[0]) != mask or read(app, paths[1]) != preview:
            return False
    return True


def resolve_product(app, order_id, production, original_raw=None):
    from pixel_order_designs import historical_profile, png
    from print_center import _complete_model_style_profile

    order = app.commerce.store.order(order_id)
    while order and order.get('remake_source_id'):
        order = app.commerce.store.order(order['remake_source_id'])
    if not order:
        return None, '找不到原訂單的商品資料'
    raw = original_raw if original_raw is not None else read(app, production['basePath'])
    if hashlib.sha256(raw).hexdigest() != production['baseSha']:
        return None, '原生產圖無法核對，無法對位商品預覽'
    image = png(raw, production['size'], dpi=True)
    historical = historical_profile(app, order, raw, image.size)
    paths = archived_paths(app, order, {**production, 'profile': historical})
    if paths:
        try:
            mask, preview = (read(app, path) for path in paths)
            product_images(mask, preview, image.getchannel('A'))
            context = order['design_json'].get('editorContext') or {}
            return {'mask':mask, 'preview':preview, 'source':'archive', 'historical':historical,
                    'productType':context.get('productType'), 'printReady':bool(historical)}, ''
        except Exception:
            app.app.logger.warning('Archived order guide could not be decoded; checking catalog assets')

    shop = app.cloud_get_json('shop_data', app.DATA_FILE, app.DEFAULT_SHOP_DATA)
    model = next((m for m in shop['models'] if m['id'] == order['model_id']), None)
    profile = _complete_model_style_profile(model, order['style_id'])
    if not profile:
        return None, '此訂單的型號與款式缺少商品預覽或刀圖'
    from physical_film import KEY
    if KEY in profile:
        return None, '目前商品採用固定毫米刀圖，須使用歷史封存的圖層及定位'
    try:
        setting_names = ('print_w', 'print_h', 'print_x', 'print_y', 'print_angle')
        if not historical or not geometry_matches((profile.get(k) for k in setting_names), image.size, historical):
            return None, '商品設定與歷史列印尺寸、座標或方向無法核對'
        mask = public_image(app, profile['print_line_img'])
        preview = public_image(app, profile['preview_mask_img'])
        product_images(mask, preview, image.getchannel('A'))
        try:
            ready = corroborated_catalog(app, order, {**production, 'profile':historical}, mask, preview)
        except Exception:
            ready = False
        return {'mask':mask, 'preview':preview, 'source':'catalog', 'historical':historical,
                'productType':product_type(model), 'printReady':ready}, ''
    except ValueError as error:
        message = str(error)
        if message == '原圖透明範圍與商品刀圖不符':
            return None, message
        return None, '商品預覽或刀圖無法驗證'
    except Exception:
        app.app.logger.warning('Order guide assets could not be read from catalog storage')
        return None, '商品預覽或刀圖無法讀取'


def product_guide(app, order_id, production):
    product, notice = resolve_product(app, order_id, production)
    if not product:
        return None, notice
    guide = guide_assets(product['mask'], product['preview'], product['source'])
    guide.update(productType=product['productType'], printReady=product['printReady'],
                 geometry=product['historical'] and [product['historical'][key] for key in GEOMETRY[:2]])
    return guide, '' if product['printReady'] else '已顯示商品參考圖。歷史刀圖或定位證據不足，禁止送印。'
