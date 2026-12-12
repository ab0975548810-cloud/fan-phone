"""Exercise the real Fabric/Canvas print path without accounts, orders or a printer."""
import base64
import io
import os
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from physical_film import EDGE, calibrate, frame_for, pixels, profile_for_dispatch

CASE = (
    (61.5, 37.5, 71, 30, (1760, 1080), (62.1, 38.1, 70.7, 29.7)),
    (67.5, 37.5, 66, 30, (1930, 1080), (68.1, 38.1, 65.7, 29.7)),
)


def fixture(w):
    alpha = Image.new('L', (round(w * 20)+64, 790))
    draw = ImageDraw.Draw(alpha)
    draw.rounded_rectangle((30, 20, alpha.width-35, 769), radius=74, fill=255)
    for x, y, r in ((300,220,93),(310,505,96),(alpha.width-230,205,45),
                    (alpha.width-230,390,13),(alpha.width-230,570,45)):
        draw.ellipse((x-r,y-r,x+r,y+r),fill=0)
    im = Image.new('RGBA', alpha.size, '#ffffff')
    im.putalpha(alpha)
    b = io.BytesIO()
    im.save(b,'PNG')  # No pixel density: W/H comes from the configured nominal profile.
    return b.getvalue()


def decode(url):
    return Image.open(io.BytesIO(base64.b64decode(url.split(',',1)[1]))).convert('RGBA')


def run():
    engine = os.environ.get('BROWSER_ENGINE','webkit')
    with sync_playwright() as pw:
        browser = getattr(pw,engine).launch()
        page = browser.new_page()
        for name in ('vendor/fabric-5.3.1.min.js','front-print-mask.js'):
            page.add_script_tag(path=str(ROOT/'static'/name))
        for i,(w,h,x,y,dims,rect) in enumerate(CASE):
            custom = sys.argv[i+1] if len(sys.argv)>i+1 else None
            raw = Path(custom).read_bytes() if custom else fixture(w)
            cfg = dict(print_w=w,print_h=h,print_x=x,print_y=y,print_angle=0,
                       film_bleed_mm=.3,film_bleed_source=EDGE)
            calibrate(cfg,raw,raw)
            frame = frame_for(cfg)
            assert 'sources' not in frame and pixels(frame)==dims
            dispatch = profile_for_dispatch(dict(width_mm=w,height_mm=h,left_mm=x,top_mm=y,angle=0),frame)
            assert tuple(dispatch[k] for k in ('width_mm','height_mm','left_mm','top_mm'))==rect
            nominal = pixels(dict(frame,bleed=0))
            data = page.evaluate("""async ({url,frame,nominal,dims})=>{
                const api=BenfuwanPrintMask;
                const image=await api.loadImage(url,'fixture');
                const mask=api.normalizeMaskImage(image);
                const c=new fabric.StaticCanvas(null,{width:frame.width*3,height:frame.width*3*image.naturalHeight/image.naturalWidth,
                    enableRetinaScaling:false,backgroundColor:'#cf5381'});
                const mark=new fabric.Rect({left:c.width*.43,top:c.height*.35,width:8,height:10,
                    fill:'#22ab5b',strokeWidth:0,objectCaching:false});
                c.add(mark);
                const before=[mark.left,mark.top,mark.width,mark.height];
                const old=api.renderPrint(c,mask,...nominal);
                const output=api.renderEdgeBleed(c,mask,...dims,frame);
                if(JSON.stringify(before)!==JSON.stringify([mark.left,mark.top,mark.width,mark.height]))
                    throw new Error('artwork transform changed');
                // Use a genuinely empty artwork canvas for the transparency assertion.
                c.remove(mark);
                c.backgroundColor='transparent';
                const blank=api.renderEdgeBleed(c,mask,...dims,frame);
                return [old.toDataURL(),output.toDataURL(),blank.toDataURL()];
            }""",dict(url='data:image/png;base64,'+base64.b64encode(raw).decode(),frame=frame,nominal=nominal,dims=dims))
            old,new,blank = map(decode,data)
            assert new.size == blank.size == dims, (engine, w, new.size, blank.size, dims)
            assert not blank.getchannel('A').getbbox(), (engine, w, 'empty art gained ink')
            dx,dy = [(n-o+1)//2 for n,o in zip(dims,nominal)]
            aligned = Image.new('RGBA', dims)
            aligned.paste(old,(dx,dy))
            outside = aligned.getchannel('A').point(lambda v:255 if v>=128 else 0)
            ImageDraw.floodfill(outside,(0,0),127)
            outside = outside.point(lambda v:255 if v==127 else 0)
            inside = ImageChops.invert(outside)
            for a,b in zip(aligned.split(),new.split()):
                assert not ImageChops.multiply(ImageChops.difference(a,b),inside).getbbox()
            added = ImageChops.subtract(new.getchannel('A'),aligned.getchannel('A'))
            assert sum(added.histogram()[1:])>10000 and added.getbbox()
            # Four extreme sides must have actual ink, not just a larger blank canvas.
            a=new.getchannel('A')
            assert all(a.crop(box).getextrema()[1]>=128 for box in (
                (0,0,1,dims[1]),(dims[0]-1,0,dims[0],dims[1]),
                (0,0,dims[0],1),(0,dims[1]-1,dims[0],dims[1])))
            print(f'{engine}: {w} × {h} mm -> {dims}; artwork and hole pixels unchanged; four sides inked',flush=True)
        browser.close()


if __name__=='__main__':
    run()
