
"""Synthetic editor for the existing QA service."""
import io
import json
import os
from pathlib import Path
import time

from flask import abort, redirect, request, session
from PIL import Image, ImageDraw

if (os.getenv('RAILWAY_PROJECT_ID'),os.getenv('RAILWAY_ENVIRONMENT_ID'),os.getenv('RAILWAY_SERVICE_ID')) != (
    '62673372-609e-4fc2-b86f-c0e75b46fdaa','49f531ce-e0ae-46e9-b37f-55e08218eb42','6bf54261-6c00-49fa-a819-89c8ba029c0f'
):
    raise RuntimeError('Dedicated QA service required')
if os.getenv('IPHONE_QA')!='1' or len(os.getenv('ADMIN_PASSWORD',''))<20 or len(os.getenv('FLASK_SECRET_KEY',''))<32:
    raise RuntimeError('Dedicated QA login required')
if any(os.getenv(k) for k in ('DATABASE_URL','FAN_DATABASE_BACKEND','SUPABASE_URL','SUPABASE_SERVICE_ROLE_KEY',
    'R2_ACCESS_KEY_ID','R2_SECRET_ACCESS_KEY','LEGACY_CATALOG_ORIGIN','RUNPOD_API_KEY','YUN_PRINT_DEVICE_ID','YUN_PRINT_DEVICE_KEY')):
    raise RuntimeError('External credentials are forbidden in QA')
if not any(line.split()[4]=='/qa-data' for line in Path('/proc/self/mountinfo').read_text().splitlines()):
    raise RuntimeError('Dedicated QA disk required')
data=Path('/qa-data/pr131-synthetic')
data.mkdir(exist_ok=True)
os.environ.update(BENFUWAN_PRODUCTION='1',SESSION_COOKIE_SECURE='true',COMMERCE_DURABLE_LOCAL='1',
    COMMERCE_DB_PATH=str(data/'qa.sqlite3'),PRINT_DB_PATH=str(data/'qa.sqlite3'),YUN_PRINT_ENABLED='false',
    YUN_AUTO_PRINT_ENABLED='false',ORDER_REMAKE_ENABLED='false',ORDER_PIXEL_REPRINT_ENABLED='false')
import app as module
from commerce_patch import install as commerce_install
from print_center import install as print_install
from security_perf import install as security_install
app=module.app
app.config.update(SESSION_COOKIE_NAME='fan_qa131_session',MAX_CONTENT_LENGTH=60*1024*1024)
module.SAVE_DIR=str(data/'artwork')
module.DATA_FILE=str(data/'catalog.json')
module.ASSETS_FILE=str(data/'assets.json')
module.TEMPLATES_FILE=str(data/'templates.json')
Path(module.SAVE_DIR).mkdir(exist_ok=True)
security_install(module)
commerce_install(module)
print_install(module)
BUILD=Path(__file__).with_name('qa131-build.txt').read_text().strip()
fixtures={'QA131-PHONE':('手機殼',(2030,4241),'phone_case'),'QA131-FILM':('鏡頭底膜',(1743,1063),'camera_film')}

def fixture(order_id,title,size,product_type):
    w,h=size
    art=Image.new('RGBA',size)
    draw=ImageDraw.Draw(art)
    for x,y,label,color in ((.24,.34,'A','#cc5677'),(.57,.47,'B','#705ac0'),(.50,.76,'C','#f6a83c')):
        r=min(w,h)*.12
        cx,cy=x*w,y*h
        draw.ellipse((cx-r,cy-r,cx+r,cy+r),fill=color)
        draw.text((cx,cy),label,fill='white',anchor='mm')
    mask=Image.new('RGBA',size,'white')
    guide=Image.new('RGBA',size)
    hole=(int(w*.74),int(h*.06),int(w*.89),int(h*.21))
    ImageDraw.Draw(mask).ellipse(hole,fill=(0,0,0,0))
    g=ImageDraw.Draw(guide)
    g.rectangle((1,1,w-2,h-2),outline='#c69cae',width=4)
    g.ellipse(hole,outline='#c69cae',width=4)
    def asset(label,image):
        path=f'orders_{order_id}_sources_{label}.png'
        target=Path(module.SAVE_DIR,path)
        if not target.exists():image.save(target,dpi=(720,720))
        return path
    artwork=asset('print',art)
    design={'modelId':order_id,'styleId':product_type,
        'production':{'maskPath':asset('mask',mask),'printW':w*25.4/720,'printH':h*25.4/720},
        'editorContext':{'previewPath':asset('preview',guide),'productType':product_type,'printX':0,'printY':0,'printAngle':0}}
    record=dict(id=order_id,customer_name='Synthetic QA',model_id=order_id,model_name=title,style_id=product_type,
        style_name='720 DPI 隔離素材',print_path=artwork,status='待處理',created_at_unix=int(time.time()),design_json=design)
    with module.commerce.store.connection() as db:
        db.execute('INSERT OR IGNORE INTO orders(id,value) VALUES (?,?)',(order_id,json.dumps(record)))
        db.commit()

for order_id,details in fixtures.items():fixture(order_id,*details)
for path,contents in ((module.ASSETS_FILE,{'stickers':[],'categories':['全部']}),
                      (module.TEMPLATES_FILE,{'templates':[],'categories':['全部']})):
    Path(path).write_text(json.dumps(contents),encoding='utf-8')

def guard():
    path=request.path
    if path in ('/_qa_health','/login') or (path.startswith('/static/') and request.method in ('GET','HEAD')):return None
    if not session.get('logged_in'):
        if request.method=='GET':return redirect('/login')
        abort(401)
    if path in ('/','/admin','/logout','/api/health','/api/assets','/api/templates','/api/shop_data','/api/checkout-preparation'):return None
    prefix='/admin/order-design/'
    if request.method=='GET' and path.startswith(prefix) and path[len(prefix):] in fixtures:return None
    if path.startswith('/api/admin/order-design/'):
        order,_,tail=path[len('/api/admin/order-design/'):].partition('/')
        if order in fixtures and (
           request.method=='POST' and tail in ('pixel/open','pixel/extract','pixel/save','revision/review')
           or request.method=='GET' and tail.startswith(('pixel/assets/','revision/assets/'))
        ):return None
    abort(404)

app.before_request_funcs.setdefault(None,[]).insert(0,guard)

@app.after_request
def qa_headers(response):
    response.headers['X-Robots-Tag']='noindex, nofollow'
    return response

@app.get('/_qa_health')
def qa_health():
    return {'qa':'pr131','baseSha':BUILD,'isolated':not module.USE_SUPABASE,'dispatch':False}

def qa_home():
    return """<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>FAN #131 隔離驗收</title>
    <main style="max-width:40rem;margin:2rem auto;padding:1rem;font:18px system-ui">
    <h1>FAN #131 隔離驗收</h1><p>使用合成素材。修改只儲存在測試站。</p>
    <ul><li><a href="/admin/order-design/QA131-PHONE?pixel=1">手機殼 2030 × 4241</a></li>
    <li><a href="/admin/order-design/QA131-FILM?pixel=1">鏡頭底膜 1743 × 1063</a></li></ul>
    <p>提取 A、B 或 C，接著拖曳、雙指旋轉、刪除及復原。測試轉向、切換 App，以及有手指留在工具列時中斷手勢。以「儲存草稿」保存。</p>
    </main></html>"""

for rule in list(app.url_map.iter_rules()):
    if rule.rule in ('/','/admin'):app.view_functions[rule.endpoint]=qa_home

