"""Calibrated full-frame PNGs for explicitly configured camera films."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO

from PIL import Image


VERSION = 'physical-film-v1'
DPI = Decimal(720)
MM_PER_INCH = Decimal('25.4')
KEY = 'film_bleed_mm'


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
    if min(w, h) <= 0 or bleed < 0 or mm(profile.get('print_angle', 0)) != 0:
        raise ValueError('固定毫米底膜需要正確的 W/H、非負出血及 0° 治具定位')
    if x - bleed < 0 or y - bleed < 0 or x + w + bleed > 200 or y + h + bleed > 230:
        raise ValueError('底膜含出血範圍超出 A5 治具的 200 × 230 mm 有效區域')
    frame = dict(version=VERSION, width=float(w), height=float(h),
                 left=float(x), top=float(y), bleed=float(bleed))
    width, height = pixels(frame)
    if not width or not height or width * height > 18_000_000:
        raise ValueError('底膜含出血的 720 DPI 圖檔超出像素上限')
    return frame


def extended_size(frame, preview=False):
    border = Decimal(0) if preview else mm(frame['bleed']) * 2
    return mm(frame['width']) + border, mm(frame['height']) + border


def pixels(frame):
    return tuple(int((edge * DPI / MM_PER_INCH).to_integral_value(rounding=ROUND_HALF_UP))
                 for edge in extended_size(frame))


def validate_png(raw, frame, *, preview=False):
    """Check physical page size from pHYs. The PNG canvas is the datum."""
    label = '實物預覽遮罩' if preview else '打印線圖'
    with Image.open(BytesIO(raw)) as image:
        density = image.info.get('dpi')
        if image.format != 'PNG' or not density or (
            'A' not in image.getbands() and 'transparency' not in image.info
        ):
            raise ValueError(f'{label}請匯出保留 DPI 與透明度的 PNG')
        if abs(density[0] - density[1]) > .03 or min(density) <= 0:
            raise ValueError(f'{label}的橫向與縱向 DPI 必須相同')
        for actual, dpi, measured in zip(image.size, density, extended_size(frame, preview)):
            # PNG stores integral pixels per metre. Allow its rounding and one
            # half source pixel for rasterizing the page, independently per axis.
            if abs(Decimal(actual) - measured * mm(dpi) / MM_PER_INCH) > Decimal('.51') + measured * Decimal('.0005'):
                raise ValueError(f'{label}的 PNG 全畫布毫米尺寸與設定不符，匯出時請保留整頁')
        lo, hi = image.convert('RGBA').getchannel('A').getextrema()
        if lo != 0 or hi != 255:
            raise ValueError(f'{label}須包含實心範圍與透明孔位')


def profile_for_dispatch(profile, frame):
    """Expand around the original registered footprint on both machine axes."""
    if not frame:
        return profile
    nominal = (frame['width'], frame['height'], frame['left'], frame['top'], 0)
    for key, expected in zip(('width_mm', 'height_mm', 'left_mm', 'top_mm', 'angle'), nominal):
        if abs(mm(profile.get(key)) - mm(expected)) > Decimal('.001'):
            raise ValueError('底膜治具定位與訂單封存資料不一致，請先核對')
    width, height = extended_size(frame)
    bleed = mm(frame['bleed'])
    return {**profile, 'width_mm': float(width), 'height_mm': float(height),
            'left_mm': float(mm(frame['left']) - bleed), 'top_mm': float(mm(frame['top']) - bleed)}
