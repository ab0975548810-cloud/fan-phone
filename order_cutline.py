"""Archived storefront overlay mapped into the printed PNG frame."""
import io
import math

from PIL import Image

from design_sources import read


def proof(app, order_id, production):
    order = app.commerce.store.order(order_id)
    while order and order.get('remake_source_id'):
        order = app.commerce.store.order(order['remake_source_id'])
    if not order:
        return None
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
    profile = production.get('profile')
    try:
        geometry = tuple(float(value) for value in (spec['printW'], spec['printH'], context['printX'],
                                                     context['printY'], context['printAngle']))
        if not all(map(math.isfinite, geometry)) or not all(
                abs(mm * 720 / 25.4 - pixels) <= 1 for mm, pixels in zip(geometry[:2], production['size'])):
            return None
        if profile and any(abs(value - float(profile[field])) > 0.01 for value, field in zip(
                geometry, ('width_mm', 'height_mm', 'left_mm', 'top_mm', 'angle'))):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return mask, preview


def aligned_overlay(app, paths, size):
    mask_path, preview_path = paths
    # Same frame mapping as front-print-mask.js: source assets share the full
    # editor frame, while the 720 DPI PNG is cropped to the print mask's alpha.
    with Image.open(io.BytesIO(read(app, mask_path))) as mask:
        alpha = mask.convert('RGBA').getchannel('A')
        crop = alpha.getbbox()
        if not crop or alpha.getextrema()[0] != 0:
            raise ValueError('封存刀圖透明範圍無效')
        frame = (mask.width, mask.height)
    with Image.open(io.BytesIO(read(app, preview_path))) as preview:
        width, height = size
        scale = min(1.0, 1400 / max(width,height))
        dimensions = (max(1,round(width*scale)), max(1,round(height*scale)))
        box = tuple(value * axis / original for value, axis, original in zip(crop, preview.size * 2, frame * 2))
        pixels = preview.convert('RGBA').transform(dimensions, Image.Transform.EXTENT, box, Image.Resampling.BICUBIC)
    output = io.BytesIO()
    pixels.save(output,'PNG')
    return output.getvalue()
