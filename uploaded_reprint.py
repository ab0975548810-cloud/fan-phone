"""Explicit one-copy reprint of an uploaded camera-film bleed derivative."""
import hashlib
import io
import math
import os
import re
import uuid

from flask import request, session
from itsdangerous import BadData, URLSafeTimedSerializer
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from physical_film import EDGE, frame_for, mm, pixels, profile_for_dispatch

MAX_PNG = 12 * 1024 * 1024
GEOMETRY = ("width_mm", "height_mm", "left_mm", "top_mm", "angle")
TERMINAL = ("COMPLETED", "FAILED", "CANCELED")
MODE = "uploaded-camera-film-bleed-v1"


def enabled(app):
    return getattr(app, "POSTGRES_MODE", False) and os.environ.get("ORDER_UPLOAD_REPRINT_ENABLED") == "true"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def verify_artwork(raw, old, frame):
    """Require explicit 720 DPI and preserve every inked pixel and enclosed hole."""
    from pixel_order_designs import png

    if not 32 <= len(raw) <= MAX_PNG or not 32 <= len(old) <= MAX_PNG:
        raise ValueError("生產 PNG 必須小於 12 MB")
    nominal = pixels(dict(frame, bleed=0))
    bounds = pixels(frame)
    original, output = png(old, nominal, True), png(raw, bounds, True)
    with Image.open(io.BytesIO(old)) as source, Image.open(io.BytesIO(raw)) as candidate:
        if source.info.get("icc_profile") != candidate.info.get("icc_profile"):
            raise ValueError("新版色彩描述檔與原印檔不同")
    anchor = tuple(math.ceil((after-before)/2) for before, after in zip(nominal, bounds))
    base = Image.new("RGBA", bounds)
    base.paste(original, anchor)
    alpha = base.getchannel("A")
    if alpha.getextrema() != (0, 255):
        raise ValueError("原印檔缺少可核對的透明邊或實心圖案")
    silhouette = alpha.point(lambda n: 255 if n >= 128 else 0)
    exterior = silhouette.copy()
    ImageDraw.floodfill(exterior, (0, 0), 127)
    exterior = exterior.point(lambda n: 255 if n == 127 else 0)
    radius = math.ceil(frame["bleed"] * 720 / 25.4) + 2
    permitted = ImageChops.multiply(exterior, silhouette.filter(ImageFilter.MaxFilter(2*radius+1)))
    permitted = ImageChops.subtract(permitted, alpha.point(lambda n: 255 if n else 0))
    keep = ImageChops.invert(permitted)
    # Ignore invisible RGB on transparent pixels; every rendered pixel and
    # enclosed hole's alpha remains byte-identical in the original footprint.
    if ImageChops.multiply(ImageChops.difference(alpha, output.getchannel("A")), keep).getbbox():
        raise ValueError("新版改到原圖、孔位或出血範圍以外，禁止送印")
    ink = alpha.point(lambda n: 255 if n else 0)
    if any(ImageChops.multiply(ImageChops.difference(a,b), ink).getbbox()
           for a,b in zip(base.split()[:3], output.split()[:3])):
        raise ValueError("新版原圖像素有變更，禁止送印")
    added = ImageChops.subtract(output.getchannel("A"), alpha)
    if not added.getbbox():
        raise ValueError("未偵測到新增的出血")
    visible = output.getchannel("A").point(lambda n: 255 if n else 0)
    canonical = Image.composite(output, Image.new("RGBA", bounds), visible)
    return {"pixelSize": list(bounds), "pixelHash": sha(canonical.tobytes())}


def settings(app, service, order_id):
    from catalog_products import product_type
    from print_center import _complete_model_style_profile
    order = service._order(order_id)
    service._assert_order_printable(order)
    if order.get("remake_source_id"):
        raise ValueError("請選擇原始訂單，不可用重製或補印單當來源")
    shop = app.cloud_get_json("shop_data", app.DATA_FILE, app.DEFAULT_SHOP_DATA)
    model = next((m for m in shop.get("models", []) if str(m.get("id")) == str(order.get("model_id"))), None)
    if not model or product_type(model) != "camera_film" or str(model.get("direct_style_id")) != str(order.get("style_id")):
        raise ValueError("只支援已校正的獨立鏡頭底膜訂單")
    frame = frame_for(_complete_model_style_profile(model, str(order["style_id"])) or {})
    if not frame or frame["version"] != EDGE or mm(frame["bleed"]) != mm(".30") or frame["angle"] != 0:
        raise ValueError("只支援 0° 與每邊 0.30 mm 外緣出血設定")
    jobs = service.store.jobs_for_order(order_id)
    source = next((j for j in jobs if j.get("attempt_no") == 1 and j.get("profile_complete")
                   and not j.get("manual_independent") and j.get("state") in TERMINAL
                   and not j.get("ambiguous_operation")), None)
    if not source or not re.fullmatch(r"[0-9a-f]{64}", source.get("artwork_sha256") or ""):
        raise ValueError("找不到已結束、具有原始印檔與定位證據的首筆任務")
    if any(source.get(k) is None for k in GEOMETRY):
        raise ValueError("原始任務定位不完整")
    profile = profile_for_dispatch({k: float(source[k]) for k in GEOMETRY}, frame)
    raw = service._download_artwork(source["artwork_path"])
    if sha(raw) != source["artwork_sha256"]:
        raise ValueError("原任務印檔的雜湊不符")
    return order, source, frame, profile, raw


def prepare_job(app, order, source, profile, upload, proof, actor):
    """One private immutable attempt. Parent order and original attempt stay unchanged."""
    from order_designs import digest, persist_asset
    from psycopg.types.json import Jsonb

    order_id = order["id"]
    # A different metadata encoding of the same pixels is still the same job.
    fingerprint = digest([MODE, order_id, source["id"], source["artwork_sha256"], proof["pixelHash"], profile])
    audit_key = "upload-reprint-" + fingerprint
    with app.SUPABASE.print_order_transaction(order_id) as tx:
        prior = tx.run("""SELECT to_jsonb(j) FROM public.print_events e JOIN public.print_jobs j ON j.id=e.job_id
                          WHERE e.event_key=%s AND j.order_id=%s""", (audit_key, order_id))
        if prior:
            return prior[0], fingerprint
        live = tx.run("""SELECT to_jsonb(o) FROM public.orders o WHERE id=%s FOR UPDATE""", (order_id,))
        if not live or live[0]["status"] == "作廢" or live[0].get("print_path") != order.get("print_path"):
            raise ValueError("原訂單已變更，請重新核對")
        current_jobs = tx.run("SELECT to_jsonb(j) FROM public.print_jobs j WHERE order_id=%s FOR UPDATE", (order_id,))
        fresh = next((j for j in current_jobs if j["id"] == source["id"]), None)
        if (not fresh or fresh.get("artwork_sha256") != source["artwork_sha256"]
                or not fresh["profile_complete"] or any(mm(fresh[k]) != mm(source[k]) for k in GEOMETRY)
                or any(j["state"] not in TERMINAL or j.get("ambiguous_operation") for j in current_jobs)):
            raise ValueError("原任務已變更或仍有待確認的送印，請先查核，不會重送")
        if tx.run("""SELECT to_jsonb(j.id) FROM public.print_jobs j JOIN public.orders o ON j.order_id=o.id
                     WHERE o.remake_source_id=%s AND
                      (j.state NOT IN ('COMPLETED','FAILED','CANCELED') OR coalesce(j.ambiguous_operation,'')<>'')""", (order_id,)):
            raise ValueError("同一來源仍有重製任務在處理，不會重送")
        path = persist_asset(app, order_id, upload)
        job = tx.run("""INSERT INTO public.print_jobs(id,order_id,attempt_no,manual_independent,sku_id,
                       artwork_path,artwork_sha256,artwork_token_nonce,profile_complete,width_mm,height_mm,left_mm,
                       top_mm,angle,copies,channel,spot_color,state)
                       VALUES (%s,%s,%s,true,%s,%s,%s,%s,true,%s,%s,%s,%s,%s,1,'1','','PREPARED')
                       RETURNING to_jsonb(print_jobs)""",
                     (uuid.uuid4(),order_id,max(j["attempt_no"] for j in current_jobs)+1,source.get("sku_id"),
                      path,sha(upload),uuid.uuid4().hex,*(profile[k] for k in GEOMETRY)))[0]
        tx.run("""INSERT INTO public.print_events(id,job_id,event_key,event_type,payload_json)
                  VALUES (%s,%s,%s,'MANUAL_REPRINT_AUTHORIZED',%s) RETURNING to_jsonb(id)""",
               (uuid.uuid4(),job["id"],audit_key,Jsonb(dict(mode=MODE,actor=actor,sourceJobId=source["id"],
                baseSha=source["artwork_sha256"], outputSha=sha(upload), parameters=profile))))
        return job, fingerprint


def handle(app, service, send):
    from print_center import PrintError, _public_job

    if not enabled(app):
        raise PrintError("UPLOAD_REPRINT_DISABLED", "上傳補印尚未啟用", 403)
    # Same-origin browser POST; the custom header disallows opaque cross-site forms.
    if request.headers.get("X-Upload-Reprint") != "1":
        raise PrintError("UPLOAD_REPRINT_ORIGIN", "請從列印中心開啟上傳補印", 403)
    if not request.content_length or request.content_length > MAX_PNG + 16384:
        raise PrintError("UPLOAD_REPRINT_SIZE", "單張 PNG 上限為 12 MB", 413)
    order_id = str(request.form.get("order_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", order_id) or len(request.files.getlist("artwork")) != 1:
        raise PrintError("UPLOAD_REPRINT_INPUT", "請提供原訂單與單張 PNG", 400)
    raw = request.files["artwork"].stream.read(MAX_PNG + 1)
    try:
        order, source, frame, profile, old = settings(app, service, order_id)
        proof = verify_artwork(raw, old, frame)
        nonce = session.setdefault("upload_reprint_nonce", uuid.uuid4().hex)
        binder = URLSafeTimedSerializer(app.app.secret_key, salt=MODE)
        intended = dict(nonce=nonce,order=order_id,file=sha(raw),source=str(source["id"]),
                        base=source["artwork_sha256"],profile=profile)
        if not send:
            return app.no_cache_json({"status":"success","ticket":binder.dumps(intended),
                                      "profile":profile,"pixel_size":proof["pixelSize"]})
        try:
            accepted = binder.loads(request.form.get("ticket") or "", max_age=600)
        except BadData as error:
            raise ValueError("核對憑證逾時或不符，請重新核對") from error
        if accepted != intended:
            raise ValueError("圖檔、原任務或列印設定已變更，請重新核對")
        if not service.vendor_ready:
            raise PrintError("VENDOR_NOT_READY", "瑞印未連線，沒有建立任務", 503)
        actor = str(session.get("admin_user") or session.get("username") or "authenticated_admin")[:100]
        job, fingerprint = prepare_job(app, order, source, profile, raw, proof, actor)
        if job["state"] == "PREPARED":
            job = service.send(job["id"], "upload-send-" + fingerprint, manual_reprint=True)
        if job.get("vendor_taskid") and job["state"] in ("QUEUED", "STARTING", "PRINTING", "COMPLETED"):
            return app.no_cache_json({"status":"success","job":_public_job(job)})
        raise PrintError("UPLOAD_REPRINT_CHECK", "送印未取得瑞印確認；請依任務紀錄查核，不要重送", 409)
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        raise PrintError("UPLOAD_REPRINT_CHECK", str(error) if isinstance(error,ValueError) else "PNG 無法驗證", 409) from error
