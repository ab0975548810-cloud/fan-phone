import base64,importlib,os,re,sys,uuid,requests
from pathlib import Path
from urllib.parse import urlsplit

_test_dsn = urlsplit(os.environ.get("TEST_POSTGRES_DSN",""))
_app_dsn = urlsplit(os.environ.get("DATABASE_URL",""))
assert _test_dsn.hostname in ("localhost","127.0.0.1","::1"), "A disposable local test database is required"
assert (_app_dsn.hostname, _app_dsn.port, _app_dsn.path) == (_test_dsn.hostname, _test_dsn.port, _test_dsn.path), "The app must target the same disposable database"
ROOT=Path(__file__).resolve().parent
os.chdir(ROOT)
os.environ["WEBAUTHN_RP_ID"]="localhost"
os.environ["WEBAUTHN_ORIGIN"]="http://localhost"
os.environ["ADMIN_PASSKEYS_FILE"]="/tmp/fan-test-passkeys-noprod.json"
os.environ["FLASK_SECRET_KEY"]="qa-only-do-not-deploy-synthetic"
os.environ["ADMIN_PASSWORD"]="qa-only-fan-fake-password"
os.environ["BENFUWAN_PRODUCTION"]="1"
os.environ["R2_PRIVATE_BUCKET"]="qa-private"
os.environ["R2_PUBLIC_BUCKET"]="qa-catalog"
os.environ["FILE_STORAGE_BACKEND"]="r2"
os.environ["YUN_PRINT_ENABLED"]="false"
os.environ["YUN_AUTO_PRINT_ENABLED"]="false"
for k in ("R2_ROLLBACK_MIRROR","SUPABASE_URL","SUPABASE_SERVICE_ROLE_KEY","RUNPOD_API_KEY","RUNPOD_ENDPOINT_ID","KOUKOUTU_API_KEY"):
    os.environ.pop(k,None)
def fail(msg): raise SystemExit("POSTGRES WEBSITE QA FAIL: "+msg)
def network_forbidden(*a,**kw): raise AssertionError("Unexpected outbound HTTP in synthetic test")
requests.Session.request=network_forbidden
# 3) Import Flask app and install the exact production middleware set.
app_module = importlib.import_module("app")
installers = [
    ("passkey_auth", "install"),
    ("security_perf", "install"),
    ("quality_perf_patch", "install"),
    ("ai_runtime_patch", "install"),
    ("admin_perf_patch", "install"),
    ("order_color_patch", "install"),
    ("asset_category_patch", "install"),
    ("template_editor_patch", "install"),
    ("order_management_patch", "install"),
    ("commerce_patch", "install"),
    ("print_center", "install"),
]
for module_name, fn_name in installers:
    module = importlib.import_module(module_name)
    getattr(module, fn_name)(app_module)


assert "supabase" not in sys.modules, "Supabase SDK unexpectedly loaded"
assert app_module.POSTGRES_MODE
app_module.SUPABASE.table("app_store").insert({"key":"shop_data","value":app_module.DEFAULT_SHOP_DATA}).execute()
from object_storage import R2Bucket
from botocore.exceptions import ClientError
from io import BytesIO
import object_storage
class FakeS3:
    def __init__(self): self.entries = {}
    def put_object(self, Bucket, Key, Body, ContentType, **kwargs):
        ident=(Bucket,Key)
        if ident in self.entries and kwargs.get("IfNoneMatch")=="*":
            raise ClientError({"ResponseMetadata":{"HTTPStatusCode":412},"Error":{"Code":"PreconditionFailed"}},"PutObject")
        self.entries[ident]=(bytes(Body),ContentType)
    def get_object(self,Bucket,Key):
        if (Bucket,Key) not in self.entries:
            raise ClientError({"ResponseMetadata":{"HTTPStatusCode":404},"Error":{"Code":"NoSuchKey"}},"GetObject")
        b,t=self.entries[Bucket,Key]
        return {"Body":BytesIO(b),"ContentType":t}
    def head_object(self,Bucket,Key):
        r=self.get_object(Bucket,Key)
        return {"ContentType":r["ContentType"]}
    def delete_objects(self,Bucket,Delete):
        for obj in Delete["Objects"]: self.entries.pop((Bucket,obj["Key"]),None)
        return {}
    def generate_presigned_url(self, cmd, Params, ExpiresIn):
        return "https://synthetic.invalid/" + Params["Bucket"] + "/" + Params["Key"]
s3=FakeS3()
object_storage.r2_client=lambda: s3
# 4) Public route checks without touching Runpod or Supabase.
client = app_module.app.test_client()
checks = [
    ("/", {200}),
    ("/api/health", {200}),
    ("/login", {200}),
    ("/admin", {301, 302, 303, 307, 308}),
]
for url, expected in checks:
    response = client.get(url, follow_redirects=False)
    if response.status_code not in expected:
        fail(f"GET {url}: HTTP {response.status_code}, expected {sorted(expected)}")

login_page = client.get('/login')
if b'id="passkey-login-button"' not in login_page.data or '使用 Face ID 登入'.encode() not in login_page.data:
    fail('Login page did not render Face ID as the primary action')
passkey_status = client.get('/api/auth/passkey/status').get_json() or {}
if not passkey_status.get('configured') or passkey_status.get('has_credentials'):
    fail(f'Unexpected initial passkey status: {passkey_status}')
if client.post('/api/admin/passkey/register/options', json={}).status_code != 401:
    fail('Passkey registration options were available before password login')
for private_read in (
    '/api/admin/get_orders',
    '/api/admin/ai_remove_diagnose',
    '/api/admin/ai-ab-test/summary',
    '/api/admin/print/jobs',
):
    if client.get(private_read).status_code != 401:
        fail(f'Admin steward data was public: GET {private_read}')


# 5) Log in and initialize private POS inventory before creating the order.
login_resp = client.post(
    "/login",
    data={"password": app_module.ADMIN_PASSWORD},
    follow_redirects=False,
)
if login_resp.status_code not in {301, 302, 303, 307, 308}:
    fail(f"POST /login: HTTP {login_resp.status_code}")
admin_resp = client.get("/admin", follow_redirects=False)
if admin_resp.status_code != 200:
    fail(f"Authenticated GET /admin: HTTP {admin_resp.status_code}")
if b"admin-orders-v3.js" not in admin_resp.data:
    fail("Authenticated /admin did not inject admin-orders-v3.js")
if b"admin-commerce-v1.js" not in admin_resp.data:
    fail("Authenticated /admin did not inject admin-commerce-v1.js")
if b"admin-print-center.js" not in admin_resp.data:
    fail("Authenticated /admin did not inject admin-print-center.js")
if b"admin-steward-v1.js" not in admin_resp.data or b"admin-steward-v1.css" not in admin_resp.data:
    fail("Authenticated /admin did not inject the read-only Benfuwan steward")
if b"admin-shell-v1.js" not in admin_resp.data or b"admin-shell-v1.css" not in admin_resp.data:
    fail("Authenticated /admin did not inject the responsive navigation shell")
if b'/admin/ai-ab-test' not in admin_resp.data:
    fail('Authenticated /admin did not expose the AI A/B test entry')
ai_ab_page = client.get('/admin/ai-ab-test', follow_redirects=False)
if ai_ab_page.status_code != 200 or b'admin-ai-ab-test.js' not in ai_ab_page.data:
    fail('Authenticated AI A/B test page was unavailable')
if b'data-nav-group="operations"' not in admin_resp.data or b'data-nav-group="catalog"' not in admin_resp.data or b'data-nav-group="system"' not in admin_resp.data:
    fail("Authenticated /admin did not render the grouped navigation shell")
if b"admin-model-profiles.js" not in admin_resp.data:
    fail("Authenticated /admin did not inject admin-model-profiles.js")
if b"admin-product-workspace-v1.js" not in admin_resp.data or b"admin-product-workspace-v1.css" not in admin_resp.data:
    fail("Authenticated /admin did not inject the product settings workspace")
if b"admin-library-workspace-v1.js" not in admin_resp.data or b"admin-library-workspace-v1.css" not in admin_resp.data:
    fail("Authenticated /admin did not inject the asset/template management workspace")
if '登入安全'.encode() not in admin_resp.data or b'id="passkey-enable"' not in admin_resp.data:
    fail('Authenticated /admin did not expose the login security panel')
passkey_admin = client.get('/api/admin/passkeys').get_json() or {}
if not passkey_admin.get('configured') or passkey_admin.get('credentials') != []:
    fail(f'Unexpected authenticated passkey settings: {passkey_admin}')

sync_resp = client.post("/api/admin/commerce_sync_skus")
sync_json = sync_resp.get_json() or {}
if sync_resp.status_code != 200 or sync_json.get("status") != "success":
    fail(f"POST /api/admin/commerce_sync_skus: {sync_resp.status_code} {sync_resp.get_data(as_text=True)[:400]}")

commerce_resp = client.get("/api/admin/commerce_data")
commerce_json = commerce_resp.get_json() or {}
if commerce_resp.status_code != 200 or commerce_json.get("status") != "success":
    fail(f"GET /api/admin/commerce_data: {commerce_resp.status_code}")
commerce = commerce_json.get("data") or {}
model = app_module.DEFAULT_SHOP_DATA["models"][0]
style = app_module.DEFAULT_SHOP_DATA["styles"][0]
sku = next((s for s in commerce.get("skus") or [] if s.get("model_id") == model["id"] and s.get("style_id") == style["id"] and s.get("color") == "透明"), None)
if not sku:
    fail("POS sync did not create the expected model/style/color SKU")
sku["cost_price"] = 100
sku["stock_qty"] = 5
sku["low_stock_threshold"] = 2
sku["track_stock"] = True
save_commerce = client.post(
    "/api/admin/save_commerce_data",
    json={"revision": commerce["revision"], "style_defaults": commerce.get("style_defaults") or {}, "skus": commerce.get("skus") or []},
)
if save_commerce.status_code != 200:
    fail(f"POST /api/admin/save_commerce_data: {save_commerce.status_code} {save_commerce.get_data(as_text=True)[:400]}")


# 6) Create a real local test order through the same JSON endpoint the frontend uses.
png_raw = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z7VQAAAAASUVORK5CYII="
)
png_url = "data:image/png;base64," + base64.b64encode(png_raw).decode("ascii")
order_payload={
        "idempotency_key": "smoke-order-00000001",
        "print_file": png_url,
        "mockup_file": png_url,
        "model_id": model["id"],
        "style_id": style["id"],
        "model_name": model["name"],
        "style_name": style["name"],
        "color_name": "透明",
        "quantity": 1,
        "customer_name": "測試先生",
        "payment_method": "現金",
        "design_json": {"smoke": True},
}
order_resp = client.post("/api/create_order",json=order_payload)
assert client.get('/api/health').get_json()['persistence'] == 'postgres'
try:
    order_json = order_resp.get_json() or {}
except Exception:
    order_json = {}
if order_resp.status_code != 200 or order_json.get("status") != "success":
    fail(f"POST /api/create_order: HTTP {order_resp.status_code}, body={order_resp.get_data(as_text=True)[:500]}")
order_id = str(order_json.get("order_id") or "")
if not order_id:
    fail("POST /api/create_order returned no order_id")
replay = client.post("/api/create_order",json=order_payload)
assert replay.status_code == 200 and replay.get_json()["order_id"] == order_id

# POS snapshot must lock cost/profit and deduct tracked stock exactly once.
commerce_after = (client.get("/api/admin/commerce_data").get_json() or {})
sku_after = next((s for s in (commerce_after.get("data") or {}).get("skus") or [] if s.get("id") == sku.get("id")), None)
if not sku_after or sku_after.get("stock_qty") != 4:
    fail(f"POS stock was not deducted from 5 to 4: {sku_after}")
pos_summary = commerce_after.get("summary") or {}
expected_profit = int(style["price"]) - 100
if round(float(pos_summary.get("gross_profit") or 0)) != expected_profit:
    fail(f"POS gross profit snapshot mismatch: {pos_summary}")


# 7) Confirm admin order API can read the created order.
orders_resp = client.get("/api/admin/get_orders?limit=10")
try:
    orders_json = orders_resp.get_json() or {}
except Exception:
    orders_json = {}
if orders_resp.status_code != 200 or orders_json.get("status") != "success":
    fail(f"GET /api/admin/get_orders: HTTP {orders_resp.status_code}, body={orders_resp.get_data(as_text=True)[:500]}")
rows = orders_json.get("data") or []
if not any(str(row.get("order_id") or row.get("id") or "") == order_id for row in rows):
    fail("Admin order list did not include the just-created smoke order")


# 8) Exercise void/restore stock reversal, then guarded production workflow.
void_resp = client.post("/api/admin/order_action", json={"idempotency_key": uuid.uuid4().hex, "order_id": order_id, "action": "void"})
if void_resp.status_code != 200:
    fail(f"Void order failed: {void_resp.status_code} {void_resp.get_data(as_text=True)[:300]}")
void_data = client.get("/api/admin/commerce_data").get_json() or {}
void_sku = next((s for s in (void_data.get("data") or {}).get("skus") or [] if s.get("id") == sku.get("id")), None)
if not void_sku or void_sku.get("stock_qty") != 5:
    fail(f"Voiding order did not restore stock to 5: {void_sku}")

restore_resp = client.post("/api/admin/order_action", json={"idempotency_key": uuid.uuid4().hex, "order_id": order_id, "action": "restore"})
if restore_resp.status_code != 200:
    fail(f"Restore order failed: {restore_resp.status_code} {restore_resp.get_data(as_text=True)[:300]}")
restore_data = client.get("/api/admin/commerce_data").get_json() or {}
restore_sku = next((s for s in (restore_data.get("data") or {}).get("skus") or [] if s.get("id") == sku.get("id")), None)
if not restore_sku or restore_sku.get("stock_qty") != 4:
    fail(f"Restoring order did not deduct stock back to 4: {restore_sku}")

for new_status in ("製作中", "待列印"):
    status_resp = client.post(
        "/api/admin/order_action",
        json={"idempotency_key": uuid.uuid4().hex, "order_id": order_id, "action": "set_status", "new_status": new_status},
    )
    status_json = status_resp.get_json() or {}
    if status_resp.status_code != 200 or status_json.get("new_status") != new_status:
        fail(
            f"Order status -> {new_status}: HTTP {status_resp.status_code}, "
            f"body={status_resp.get_data(as_text=True)[:500]}"
        )

orders_resp = client.get("/api/admin/get_orders?limit=10")
rows = (orders_resp.get_json() or {}).get("data") or []
row = next((r for r in rows if str(r.get("order_id") or r.get("id") or "") == order_id), None)
if not row or row.get("status") != "待列印":
    fail("Admin order list did not persist the production workflow status")

invalid_resp = client.post(
    "/api/admin/order_action",
    json={"idempotency_key": uuid.uuid4().hex, "order_id": order_id, "action": "set_status", "new_status": "亂填狀態"},
)
if invalid_resp.status_code != 400:
    fail(f"Invalid order status was not rejected: HTTP {invalid_resp.status_code}")



assert app_module.SUPABASE.table("orders").select("id").eq("id",order_id).execute().data == [{"id":order_id}]
assert s3.entries and {b for b,k in s3.entries}=={"qa-private"}, "order images went to wrong bucket"
assert client.get("/api/admin/get_orders?q="+order_id).get_json()["data"], "direct PostgreSQL order search failed"
print("POSTGRES_WEBSITE_FLOW_OK login / authorize / checkout / inventory / void / restore / admin-order-search / fake-private-files")

