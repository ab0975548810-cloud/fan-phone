"""Calibrated full-frame PNGs for explicitly configured camera films."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO

from PIL import Image


VERSION = 'physical-film-v1'
EDGE = 'physical-film-edge-v1'
MODE = 'film_bleed_source'
DPI = Decimal(720)
MM_PER_INCH = Decimal('25.4')
KEY = 'film_bleed_mm'
ORIGINS = 'film_origins_mm'
PAGES = 'film_pages'
ROTATED_XY = 'film_rotated_xy'


def mm(value):
    try:
        number = Decimal(str(value))
        if number.is_finite():
            return number
    except (InvalidOperation, ValueError):
        pass
    raise ValueError('底膜物理尺寸與定位必須是有效毫米數值')


def frame_for(profile):
    """W/H and X/Y describe the nominal substrate and its registered origin."""
    if KEY not in profile:
        return None
    w, h, x, y, bleed = (mm(profile.get(key)) for key in
                         ('print_w', 'print_h', 'print_x', 'print_y', KEY))
    angle = mm(profile.get('print_angle', 0))
    if min(w, h) <= 0 or bleed < 0:
        raise ValueError('固定毫米底膜需要正確的 W/H 與非負出血')
    frame = dict(version=VERSION, width=float(w), height=float(h),
                 left=float(x), top=float(y), angle=float(angle), bleed=float(bleed))
    mode = profile.get(MODE)
    if mode not in (None, '', EDGE):
        raise ValueError('不支援此底膜出血模式')
    if mode == EDGE:
        if not Decimal(0) < bleed <= Decimal('1'):
            raise ValueError('外緣延伸出血須大於 0 且不超過 1 mm')
        frame['version'] = EDGE
    if bleed and angle % 360:
        # The desktop API does not specify the rotation pivot. The expanded
        # task's origin must be measured on the rotated fixture by the operator.
        frame['rotatedXY'] = coordinates(profile.get(ROTATED_XY), '有旋轉的出血任務需填寫校正後的瑞印 X / Y')
    if mode != EDGE and PAGES in profile:
        frame['sources'] = profile[PAGES]
    for job_x, job_y, job_w, job_h in ((x, y, w, h), task_rectangle(frame)):
        if job_x < 0 or job_y < 0 or job_x + job_w > 200 or job_y + job_h > 230:
            raise ValueError('底膜列印範圍超出 A5 治具的 200 × 230 mm 有效區域')
    width, height = pixels(frame)
    if not width or not height or width * height > 18_000_000:
        raise ValueError('底膜含出血的 720 DPI 圖檔超出像素上限')
    if mode == EDGE and width * height > 4_000_000:
        raise ValueError('底膜外緣延伸超出 720 DPI 像素上限')
    return frame


def coordinates(value, message):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(message)
    return [float(mm(item)) for item in value]


def task_rectangle(frame):
    bleed = mm(frame['bleed'])
    x, y = (mm(item) for item in frame['rotatedXY']) if 'rotatedXY' in frame else (
        mm(frame['left']) - bleed, mm(frame['top']) - bleed
    )
    return x, y, *extended_size(frame)


def extended_size(frame, preview=False):
    border = Decimal(0) if preview else mm(frame['bleed']) * 2
    return mm(frame['width']) + border, mm(frame['height']) + border


def pixels(frame):
    return tuple(int((edge * DPI / MM_PER_INCH).to_integral_value(rounding=ROUND_HALF_UP))
                 for edge in extended_size(frame))


def source_page(raw, frame, *, preview=False, origin=None):
    """Register a PNG page in mm from pHYs and the supplied nominal origin."""
    label = '實物預覽遮罩' if preview else '打印線圖'
    with Image.open(BytesIO(raw)) as image:
        if image.width * image.height > 32_000_000:
            raise ValueError(f'{label}超出原始材質的像素上限')
        density = image.info.get('dpi')
        if image.format != 'PNG' or not density or (
            'A' not in image.getbands() and 'transparency' not in image.info
        ):
            raise ValueError(f'{label}請匯出保留 DPI 與透明度的 PNG')
        if abs(density[0] - density[1]) > .03 or min(density) <= 0:
            raise ValueError(f'{label}的橫向與縱向 DPI 必須相同')
        bleed = Decimal(0) if preview else mm(frame['bleed'])
        x, y = (bleed, bleed)
        if origin is not None:
            x, y = (mm(v) for v in coordinates(origin, f'請填寫{label}的實物原點 X / Y'))
        size = extended_size(frame, preview)
        page = tuple(actual * MM_PER_INCH / mm(dpi) for actual, dpi in zip(image.size, density))
        # A raster export can round the full page by half a source pixel.
        tolerance = tuple(Decimal('.51') * MM_PER_INCH / mm(dpi) + measured * Decimal('.00002')
                          for dpi, measured in zip(density, page))
        for anchor, measured, required, tol in zip((x, y), page, size, tolerance):
            if origin is None and abs(measured - required) > tol:
                raise ValueError(f'{label}的 PNG 頁面尺寸不同，請填寫實物原點 X / Y（mm）')
            start = anchor - bleed
            if start < -tol or start + required > measured + tol:
                raise ValueError(f'{label}的 PNG 頁面未涵蓋實物及設定出血，請核對來源原點')
        alpha = image.convert('RGBA').getchannel('A')
        lo, hi = alpha.getextrema()
        if lo != 0 or hi != 255:
            raise ValueError(f'{label}須包含實心範圍與透明孔位')
        # Inspect the alpha boundary only to reject accidental clipping. Its
        # size and position never determine the raster transform.
        bounds = alpha.getbbox()
        for i, anchor in enumerate((x, y)):
            source_px_mm = mm(density[i]) / MM_PER_INCH
            start = (anchor - bleed) * source_px_mm
            end = (anchor - bleed + size[i]) * source_px_mm
            if bounds[i] < start - 1 or bounds[i + 2] > end + 1:
                raise ValueError(f'{label}超出已校正範圍，請核對實物原點及出血')
        return dict(x=float(x), y=float(y), width=float(page[0]), height=float(page[1]), pixels=list(image.size))


def calibrate(profile, preview, production):
    """Persist measured page dimensions separately from the manual SKU fields."""
    frame = frame_for({key: value for key, value in profile.items() if key != PAGES})
    if frame['version'] == EDGE:
        for raw in (preview, production):
            validate_png(raw, frame)
        profile.pop(PAGES, None)
        return
    origins = profile.get(ORIGINS) or {}
    if not isinstance(origins, dict):
        raise ValueError('底膜來源原點資料錯誤')
    profile[PAGES] = {
        'preview': source_page(preview, frame, preview=True, origin=origins.get('preview')),
        'production': source_page(production, frame, origin=origins.get('production')),
    }


def validate_png(raw, frame, *, preview=False):
    if frame.get('version') == EDGE:
        with Image.open(BytesIO(raw)) as im:
            if im.format != 'PNG' or im.width * im.height > 32_000_000:
                raise ValueError('底膜遮罩須為有效的透明 PNG')
            if im.convert('RGBA').getchannel('A').getextrema() != (0, 255):
                raise ValueError('底膜遮罩須包含實心範圍與透明區域')
        return
    page = (frame.get('sources') or {}).get('preview' if preview else 'production')
    if not page or source_page(raw, frame, preview=preview, origin=(page['x'], page['y'])) != page:
        raise ValueError('底膜來源頁面尺寸或 DPI 已變更，請重新核對來源定位')


def profile_for_dispatch(profile, frame):
    """Expand around the original registered footprint on both machine axes."""
    if not frame:
        return profile
    nominal = (frame['width'], frame['height'], frame['left'], frame['top'], frame['angle'])
    for key, expected in zip(('width_mm', 'height_mm', 'left_mm', 'top_mm', 'angle'), nominal):
        if abs(mm(profile.get(key)) - mm(expected)) > Decimal('.001'):
            raise ValueError('底膜治具定位與訂單封存資料不一致，請先核對')
    left, top, width, height = task_rectangle(frame)
    return {**profile, 'width_mm': float(width), 'height_mm': float(height),
            'left_mm': float(left), 'top_mm': float(top)}
