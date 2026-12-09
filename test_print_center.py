"""Print Center safety tests. No test in this file can reach the vendor network."""
import os
import json
import copy
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from pathlib import Path

os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
os.environ["SESSION_COOKIE_SECURE"] = "false"

import app
import commerce_patch
import print_center
import supabase_resilience
from commerce_store import Store
from order_color_patch import install as install_colors
from order_management_patch import install as install_actions
from print_store import PrintStore
from print_vendor import VendorAmbiguous, YunPrintClient, vendor_order_identity, yun_sign

install_colors(app)
install_actions(app)
commerce_patch.install(app)
print_center.install(app)
app.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)

PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z7VQAAAAASUVORK5CYII="


class FakeVendor:
    def __init__(self):
        self.calls = []
        self.responses = {}
        self.timeout_paths = set()

    def __call__(self, path, payload):
        self.calls.append((path, dict(payload)))
        if path in self.timeout_paths:
            raise TimeoutError("fixture timeout")
        return self.responses.get(path, {"code": 0, "data": {"status": 0}})


class PrintCenterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        app.SAVE_DIR = str(root / "orders")
        Path(app.SAVE_DIR).mkdir()
        app.DATA_FILE = str(root / "shop.json")
        app.commerce.store = Store(app)
        app.commerce.store.path = str(root / "commerce.sqlite3")
        app.print_center.store = PrintStore(app)
        app.print_center.store.path = app.commerce.store.path
        self.fake = FakeVendor()
        self.vendor_env = {
            "YUN_AUTO_PRINT_ENABLED": "true",
            "YUN_PRINT_ENABLED": "true", "YUN_PRINT_DEVICE_ID": "device-fixture",
            "YUN_PRINT_DEVICE_KEY": "fake-key-never-production", "YUN_PRINT_BASE_URL": "https://fixture.invalid",
            "CI": "true",
        }
        self._old_print_env = {name: os.environ.get(name) for name in ("PRINT_ARTWORK_TOKEN_SECRET", "PRINT_PUBLIC_BASE_URL")}
        os.environ["PRINT_ARTWORK_TOKEN_SECRET"] = "fixture-artwork-token-secret-32-characters"
        os.environ["PRINT_PUBLIC_BASE_URL"] = "https://print.fixture.invalid"
        app.print_center.client = YunPrintClient(transport=self.fake, env=self.vendor_env, clock=lambda: 1700000000, nonce=lambda: "once-fixed")
        self.client = app.app.test_client()
        with self.client.session_transaction() as session:
            session["logged_in"] = True
        self.assertEqual(self.client.post("/api/admin/commerce_sync_skus").status_code, 200)
        data = self.client.get("/api/admin/commerce_data").get_json()["data"]
        self.sku_id = data["skus"][0]["id"]
        data["skus"][0].update(cost_price=100, stock_qty=20, track_stock=True)
        self.assertEqual(self.client.post("/api/admin/save_commerce_data", json=data).status_code, 200)
        self.order_id = self.create_order()
        # Baseline is a legitimate manual order with no historical handoff.
        # REVIEW cases are explicit fixtures and must not be prepared manually.
        data = app.commerce.read()
        for receipt in data["requests"].values():
            receipt.pop("auto_print_v1", None)
            receipt.pop("auto_print_handoff_v1", None)
        self.assertTrue(app.commerce.store.commit(data["revision"], data))
        with app.print_center.store.connection(True) as db:
            db.execute("DELETE FROM print_handoffs WHERE order_id=?", (self.order_id,))

    def test_camera_film_product_isolation_checkout_and_profile(self):
        shop = copy.deepcopy(app.DEFAULT_SHOP_DATA)
        case_model, case_style = shop['models'][0], shop['styles'][0]
        film = dict(id='film-model', name='Unrelated display name', brand='Custom',
                    product_type='camera_film', direct_style_id='film-product', status=True,
                    case_profiles={'film-product': dict(preview_mask_img=PNG, print_line_img=PNG,
                        print_w=67, print_h=37, print_x=66, print_y=30, print_angle=0)})
        style = dict(id='film-product', name='鏡頭底膜', product_type='camera_film',
                     status=True, price=490, colors=[], model_colors={})
        shop['models'].append(film); shop['styles'].append(style)
        before = copy.deepcopy(app.commerce.read()['skus'])
        version = self.client.get('/api/shop_data').get_json()['version']
        saved = self.client.post('/api/admin/print/model-profiles', json=dict(
            model_id=film['id'], style_id=style['id'], shop_data=shop, expected_version=version))
        self.assertEqual(saved.status_code, 200, saved.get_json())
        skus = app.commerce.read()['skus']
        self.assertEqual([s for s in skus if s['id'] in {r['id'] for r in before}], before)
        film_skus = [s for s in skus if s['model_id']==film['id']]
        self.assertEqual(len(film_skus), 1)
        self.assertEqual((film_skus[0]['style_id'], film_skus[0]['color']), ('film-product',''))
        self.assertFalse(any(s['model_id']==case_model['id'] and s['style_id']=='film-product' for s in skus))
        profile = app.print_center.store.profile(film_skus[0]['id'])
        self.assertEqual([profile[k] for k in ('width_mm','height_mm','left_mm','top_mm','angle')], [67,37,66,30,0])
        payload = dict(idempotency_key='film-checkout-'+uuid.uuid4().hex, model_id=film['id'],
            style_id=style['id'], print_file=PNG, mockup_file=PNG, design_json={},
            quantity=1, customer_name='Isolated film', payment_method='現金')
        with mock.patch.object(app.print_center, 'wake_dispatcher'):
            response = self.client.post('/api/create_order', json=payload)
            self.assertEqual(response.status_code, 200, response.get_json())
            repeat = self.client.post('/api/create_order', json=payload)
            self.assertEqual(repeat.get_json()['order_id'], response.get_json()['order_id'])
        order = app.commerce.store.order(response.get_json()['order_id'])
        self.assertEqual(order['unit_price'], 490)
        self.assertEqual(order['style_id'], style['id'])
        self.assertEqual(app.commerce.read()['order_finance'][order['id']]['sku_id'], film_skus[0]['id'])
        for mid, sid in ((film['id'],case_style['id']), (case_model['id'],style['id'])):
            bad = dict(payload, model_id=mid, style_id=sid, idempotency_key='bad-film-'+uuid.uuid4().hex)
            response = self.client.post('/api/create_order',json=bad)
            self.assertEqual(response.status_code,400,response.get_json())
            self.assertEqual(response.get_json()['code'],'PRODUCT_NOT_CONFIGURED')
        # Legacy stable IDs are recognized, but never inherit the crystal root.
        from catalog_products import product_type, film_ready
        self.assertEqual(product_type(dict(id='m_1792558304007',name='Renamed')), 'camera_film')
        self.assertEqual(product_type(dict(id='new',name='鏡頭底膜')), 'phone_case')
        self.assertFalse(film_ready(dict(film,direct_style_id=''),style))
        self.assertFalse(film_ready(film,dict(style,price=None)))
        self.assertFalse(film_ready(film,dict(style,colors=['白'])))

    def tearDown(self):
        for name, value in self._old_print_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.tmp.cleanup()

    def test_print_dashboard_is_paged_and_exact_lookup_is_preserved(self):
        response = self.client.get('/api/admin/print/jobs')
        self.assertEqual(response.status_code, 200)
        self.assertIn('next_offset', response.get_json())
        self.assertLessEqual(len(response.get_json()['rows']), 30)
        self.assertEqual(self.client.get('/api/admin/print/jobs?offset=bad').status_code, 400)
        self.assertEqual(self.client.get('/api/admin/print/jobs?offset=-1').status_code, 400)
        exact = self.client.get('/api/admin/print/jobs?order_id=' + self.order_id + '&offset=100')
        self.assertEqual(exact.status_code, 200)
        self.assertEqual(len(exact.get_json()['rows']), 1)
        self.assertIsNone(exact.get_json()['next_offset'])

    def create_order(self, *, style_id=None, color_name="透明", key=None):
        key = key or ("checkout-" + uuid.uuid4().hex)
        response = self.client.post("/api/create_order", json={
            "idempotency_key": key, "print_file": PNG, "mockup_file": PNG,
            "model_id": app.DEFAULT_SHOP_DATA["models"][0]["id"],
            "style_id": style_id or app.DEFAULT_SHOP_DATA["styles"][0]["id"], "color_name": color_name,
            "quantity": 1, "customer_name": "列印測試", "payment_method": "現金", "design_json": {},
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["order_id"]

    def remove_auto_marker(self, key):
        data = app.commerce.read()
        data["requests"][key].pop("auto_print_v1", None)
        data["requests"][key].pop("auto_print_handoff_v1", None)
        self.assertTrue(app.commerce.store.commit(int(data.get("revision", 0)), data))
        with app.print_center.store.connection(True) as db:
            db.execute("""UPDATE print_handoffs SET marker_version='legacy-auto-print-v1',
                state='REVIEW',next_attempt_at=NULL,last_error_code='LEGACY_CUTOFF_REVIEW'
                WHERE request_key=?""", (key,))

    def make_legacy(self, order_id=None):
        order_id = order_id or self.order_id
        data = app.commerce.read()
        finance = data["order_finance"].pop(order_id)
        self.assertTrue(app.commerce.store.commit(int(data.get("revision", 0)), data))
        return finance

    def create_legacy_job(self, state):
        order_id = self.create_order()
        finance = self.make_legacy(order_id)
        order = app.commerce.store.order(order_id)
        job = app.print_center.store.create_job(order, "", None, "0" * 64, "legacy-fixture-token")
        if state != "PREPARED":
            job = app.print_center.store.patch_job(job["id"], {"state": state})
        return order_id, finance["sku_id"], job

    def test_order_resend_check_is_read_only_and_fails_closed(self):
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": []}}
        before = copy.deepcopy(app.commerce.read())
        endpoint = "/api/admin/print/resend-check?order_id=" + self.order_id
        self.assertEqual(self.client.get(endpoint).get_json()["action"], "prepare")
        self.save_profile()
        job = self.prepare()
        self.assertEqual(self.client.get(endpoint).get_json()["action"], "send")
        for state in ("FAILED", "CANCELED"):
            app.print_center.store.patch_job(job["id"], {"state": state})
            self.assertEqual(self.client.get(endpoint).get_json()["action"], "retry")
        for state in ("UNKNOWN", "QUEUED", "SENDING", "STARTING", "CANCELING"):
            app.print_center.store.patch_job(job["id"], {"state": state})
            self.assertEqual(self.client.get(endpoint).get_json()["code"], "RECONCILE_REQUIRED")
        app.print_center.store.patch_job(job["id"], {"state": "FAILED", "vendor_taskid": "existing-task"})
        self.assertEqual(self.client.get(endpoint).get_json()["code"], "VENDOR_TASK_STILL_EXISTS")
        app.print_center.store.patch_job(job["id"], {"vendor_taskid": None, "started_at": "2026-10-19T00:00:00+00:00"})
        self.assertEqual(self.client.get(endpoint).get_json()["code"], "REPRINT_REQUIRED")
        self.assertEqual(app.commerce.read(), before)
        self.assertFalse(any(path.endswith("receiveTask") for path, _ in self.fake.calls))
        with self.client.session_transaction() as session:
            session.pop("logged_in", None)
        self.assertEqual(self.client.get(endpoint).status_code, 401)

    def test_order_resend_check_vendor_failure_or_existing_task_blocks(self):
        endpoint = "/api/admin/print/resend-check?order_id=" + self.order_id
        for data, code in (({"list": [{"order_id": self.order_id, "taskid": "existing"}]}, "VENDOR_TASK_STILL_EXISTS"),
                           ({"list": [{"order_id": self.order_id + "-p1", "taskid": "orphan"}]}, "VENDOR_TASK_STILL_EXISTS"),
                           ({"unexpected": True}, "RECONCILE_FAILED")):
            self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": data}
            self.assertEqual(self.client.get(endpoint).get_json()["code"], code)
        self.fake.timeout_paths.add("/api/Device/getAllTasks")
        self.assertEqual(self.client.get(endpoint).get_json()["code"], "RECONCILE_FAILED")
        self.assertIsNone(app.print_center.store.latest_job(self.order_id))
        self.assertFalse(any(path.endswith("receiveTask") for path, _ in self.fake.calls))

    def test_manual_reprint_completed_order_is_one_click_audited_and_idempotent(self):
        self.save_profile()
        old = self.prepare("manual-reprint-old-prepare-0001")
        sent = self.send(old["id"], key="manual-reprint-old-send-0001",
                         taskid="manual-old-task")
        self.assertEqual(sent.status_code, 200, sent.get_data(as_text=True))
        self.assertEqual(self.callback("manual-old-task", "2").status_code, 200)
        old = app.print_center.store.job(old["id"])
        self.assertEqual(old["state"], "COMPLETED")
        before_order = copy.deepcopy(app.commerce.store.order(self.order_id))
        before_commerce = copy.deepcopy(app.commerce.read())
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "manual-new-task", "status": 0}}
        with self.client.session_transaction() as session:
            session["admin_user"] = "fixture-clerk"
        key = "manual-reprint-click-00000001"
        first = self.post("manual-reprint", {"order_id": self.order_id}, key=key)
        second = self.post("manual-reprint", {"order_id": self.order_id}, key=key)
        self.assertEqual(first.status_code, 200, first.get_data(as_text=True))
        self.assertEqual(second.status_code, 200, second.get_data(as_text=True))
        new = first.get_json()["job"]
        self.assertEqual((new["id"], new["attempt_no"], new["vendor_taskid"]),
                         (second.get_json()["job"]["id"], 2, "manual-new-task"))
        stored = app.print_center.store.job(new["id"])
        for name in ("artwork_path", "artwork_sha256", "sku_id", "width_mm",
                     "height_mm", "left_mm", "top_mm", "copies", "spot_color",
                     "channel", "angle"):
            self.assertEqual(stored[name], old[name], name)
        event = app.print_center.store.event("print_events", "manual-reprint:" + key)
        self.assertEqual(event["event_type"], "MANUAL_REPRINT_AUTHORIZED")
        self.assertEqual(event["payload_json"]["actor"], "fixture-clerk")
        self.assertEqual(event["payload_json"]["source_job_id"], old["id"])
        self.assertEqual(len([p for p, _ in self.fake.calls
                             if p == "/api/Device/receiveTask"]), 2)
        self.assertFalse(any(p in ("/api/Device/startPrint", "/api/Device/pushPrint")
                             for p, _ in self.fake.calls))
        self.assertEqual(app.commerce.store.order(self.order_id), before_order)
        self.assertEqual(app.commerce.read(), before_commerce)

    def test_manual_reprint_lost_response_locks_unknown_and_never_resends(self):
        self.save_profile()
        self.fake.timeout_paths.add("/api/Device/receiveTask")
        key = "manual-reprint-timeout-000001"
        first = self.post("manual-reprint", {"order_id": self.order_id}, key=key)
        self.assertEqual((first.status_code, first.get_json()["code"]),
                         (503, "RECONCILE_REQUIRED"))
        job = app.print_center.store.latest_job(self.order_id)
        self.assertEqual((job["state"], job["ambiguous_operation"]),
                         ("UNKNOWN", "receiveTask"))
        # Browser/network replay uses the same authorization and child send
        # key. It returns the locked attempt without another receiveTask.
        replay = self.post("manual-reprint", {"order_id": self.order_id}, key=key)
        self.assertEqual(replay.status_code, 200, replay.get_data(as_text=True))
        self.assertEqual(replay.get_json()["job"]["state"], "UNKNOWN")
        self.fake.timeout_paths.clear()
        self.fake.responses["/api/Device/receiveTask"] = {"code": 0, "data": {"taskid": "after-unknown", "status": 0}}
        fresh = self.post("manual-reprint", {"order_id": self.order_id},
                          key="manual-reprint-after-unknown-0001")
        self.assertEqual(fresh.status_code, 200, fresh.get_json())
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "UNKNOWN")
        self.assertEqual(fresh.get_json()["job"]["attempt_no"], 2)
        self.assertEqual(len([p for p, _ in self.fake.calls
                             if p == "/api/Device/receiveTask"]), 2)

    def test_historical_review_has_separate_audited_manual_path_only(self):
        self.save_profile()
        checkout_key = "checkout-review-manual-reprint-0001"
        order_id = self.create_order(key=checkout_key)
        self.remove_auto_marker(checkout_key)
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "review-manual-task", "status": 0}}
        key = "manual-reprint-review-00000001"
        response = self.post("manual-reprint", {"order_id": order_id}, key=key)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        event = app.print_center.store.event("print_events", "manual-reprint:" + key)
        self.assertEqual(event["event_type"],
                         "HANDOFF_REVIEW_MANUAL_REPRINT_AUTHORIZED")
        self.assertTrue(event["payload_json"]["handoff_review"])
        handoff = app.print_center.store.handoffs_for_orders([order_id])[order_id]
        self.assertEqual(handoff["state"], "REVIEW")
        before = len([p for p, _ in self.fake.calls if p == "/api/Device/receiveTask"])
        app.print_center.dispatch_auto_once()
        self.assertEqual(len([p for p, _ in self.fake.calls
                             if p == "/api/Device/receiveTask"]), before)

    def test_manual_reprint_reconcile_never_adopts_legacy_order_task(self):
        self.save_profile()
        self.fake.timeout_paths.add('/api/Device/receiveTask')
        self.post('manual-reprint', {'order_id': self.order_id})
        job = app.print_center.store.latest_job(self.order_id)
        self.assertEqual(job['state'], 'UNKNOWN')
        self.fake.responses['/api/Device/getAllTasks'] = {'code': 0, 'data': [
            {'order_id': self.order_id, 'taskid': 'unbound-historical-task', 'status': 0}]}
        response = self.post('reconcile', {'job_id': job['id']})
        self.assertEqual(response.status_code, 200)
        updated = app.print_center.store.job(job['id'])
        self.assertEqual(updated['state'], 'UNKNOWN')
        self.assertIsNone(updated['vendor_taskid'])
        self.fake.responses['/api/Device/getAllTasks'] = {'code': 0, 'data': [
            {'order_id': vendor_order_identity(job), 'taskid': 'exact-manual-task', 'status': 0}]}
        self.assertEqual(self.post('reconcile', {'job_id': job['id']}).status_code, 200)
        self.assertEqual(app.print_center.store.job(job['id'])['vendor_taskid'], 'exact-manual-task')
        self.assertEqual(len([p for p, _ in self.fake.calls if p.endswith('receiveTask')]), 1)

    def test_manual_reprint_invalid_snapshot_creates_no_attempt(self):
        self.save_profile()
        old = self.prepare()
        app.print_center.store.patch_job(old['id'], {'profile_complete': False})
        before = app.print_center.store.jobs_for_order(self.order_id)
        response = self.post('manual-reprint', {'order_id': self.order_id})
        self.assertEqual(response.get_json()['code'], 'PROFILE_MISSING')
        self.assertEqual(app.print_center.store.jobs_for_order(self.order_id), before)
        self.assertFalse(any(p.endswith('receiveTask') for p, _ in self.fake.calls))

    def test_manual_reprint_disabled_vendor_creates_nothing(self):
        self.save_profile()
        app.print_center.client = YunPrintClient(
            transport=self.fake,
            env={**self.vendor_env, "YUN_PRINT_ENABLED": "false"})
        response = self.post("manual-reprint", {"order_id": self.order_id},
                             key="manual-reprint-disabled-000001")
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (503, "VENDOR_NOT_READY"))
        self.assertIsNone(app.print_center.store.latest_job(self.order_id))
        self.assertFalse(any(p == "/api/Device/receiveTask" for p, _ in self.fake.calls))

    def test_auto_switch_defaults_off_without_disabling_manual_reprint(self):
        self.save_profile()
        env = dict(self.vendor_env)
        env.pop("YUN_AUTO_PRINT_ENABLED")
        app.print_center.client = YunPrintClient(transport=self.fake, env=env)
        self.assertTrue(app.print_center.vendor_ready)
        self.assertFalse(app.print_center.auto_ready)
        order_id = self.create_order(key="manual-only-checkout-0001")
        before = copy.deepcopy(app.commerce.read())
        for _ in range(12):
            self.assertEqual(app.print_center.dispatch_auto_once(), [])
            self.assertEqual(app.print_center.recover_auto_handoffs_once(), [])
        self.assertEqual(app.print_center.enqueue_auto(order_id)["reason"], "AUTO_PRINT_DISABLED")
        row = app.print_center.store.handoffs_for_orders([order_id])[order_id]
        self.assertEqual((row["state"], row["attempt_count"]), ("PENDING", 0))
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "manual-only-task", "status": 0}}
        key = "manual-only-reprint-0001"
        response = self.post("manual-reprint", {"order_id": order_id}, key)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["job"]["state"], "QUEUED")
        self.assertEqual(self.post("manual-reprint", {"order_id": order_id}, key).status_code, 200)
        self.assertEqual(app.commerce.read(), before)
        self.assertEqual(len([p for p, _ in self.fake.calls if p.endswith("receiveTask")]), 1)

    def test_independent_manual_reprints_all_states_preserve_original_and_business(self):
        self.save_profile()
        for state in ("PREPARED", "SENDING", "QUEUED", "STARTING", "PRINTING",
                      "CANCELING", "UNKNOWN", "COMPLETED", "FAILED", "CANCELED"):
            with self.subTest(state=state):
                self.order_id = self.create_order()
                old = self.prepare()
                old = app.print_center.store.patch_job(old["id"], {
                    "state": state, "vendor_taskid": "original-" + state})
                before = copy.deepcopy(app.commerce.read())
                before_order = copy.deepcopy(app.commerce.store.order(self.order_id))
                self.fake.responses["/api/Device/receiveTask"] = {
                    "code": 0, "data": {"taskid": "independent-" + state, "status": 0}}
                result = self.post("manual-reprint", {"order_id": self.order_id})
                self.assertEqual(result.status_code, 200, result.get_json())
                new = app.print_center.store.latest_job(self.order_id)
                self.assertTrue(new["manual_independent"])
                self.assertEqual(new["attempt_no"], 2)
                self.assertEqual(app.print_center.store.job(old["id"]), old)
                for field in ("artwork_path", "artwork_sha256", "width_mm", "height_mm",
                              "left_mm", "top_mm", "angle", "copies", "channel"):
                    self.assertEqual(new[field], old[field])
                self.assertEqual(app.commerce.read(), before)
                self.assertEqual(app.commerce.store.order(self.order_id), before_order)
                # Late original callback must neither quarantine nor cancel a
                # deliberately independent new task.
                self.assertEqual(self.callback("original-" + state, "2").status_code, 200)
                self.assertEqual(app.print_center.store.job(new["id"])["state"], "QUEUED")
                # A manual task's callback never changes commerce/order status.
                after_original = copy.deepcopy(app.commerce.store.order(self.order_id))
                commerce_after_original = copy.deepcopy(app.commerce.read())
                self.assertEqual(self.callback("independent-" + state, "1").status_code, 200)
                self.assertEqual(app.commerce.store.order(self.order_id), after_original)
                self.assertEqual(app.commerce.read(), commerce_after_original)
                for field in ("print_path", "mockup_path", "total", "quantity"):
                    self.assertEqual(after_original[field], before_order[field])
        self.assertFalse(any(p.endswith(("cancelTask", "startPrint", "pushPrint"))
                             for p, _ in self.fake.calls))

    def test_independent_manual_authorization_concurrent_keys(self):
        self.save_profile()
        old = self.prepare()
        source = app.print_center.store.job(old["id"])
        def authorize(key):
            return app.print_center.store.authorize_manual_reprint(
                self.order_id, key, "same-order-hash", "fixture", "待處理",
                {"artwork_token_nonce": uuid.uuid4().hex})
        with ThreadPoolExecutor(max_workers=6) as pool:
            same = list(pool.map(authorize, ["independent-same-key-0001"] * 6))
        self.assertEqual(len({r["job"]["id"] for r in same}), 1)
        with ThreadPoolExecutor(max_workers=6) as pool:
            distinct = list(pool.map(authorize, [f"independent-distinct-{i:04}" for i in range(6)]))
        self.assertEqual(len({r["job"]["id"] for r in distinct}), 6)
        self.assertEqual(len({r["job"]["attempt_no"] for r in distinct}), 6)
        self.assertEqual(app.print_center.store.job(old["id"]), source)

    def test_independent_manual_same_click_concurrent_send_once(self):
        self.save_profile()
        entered, release = threading.Event(), threading.Event()
        original = self.fake
        def transport(path, payload):
            if path.endswith("receiveTask"):
                entered.set()
                self.assertTrue(release.wait(10))
            return original(path, payload)
        app.print_center.client.transport = transport
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "same-click-concurrent", "status": 0}}
        def click():
            with app.app.test_request_context():
                return app.print_center.manual_reprint(
                    self.order_id, "independent-concurrent-click-0001", "fixture")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(click)
            self.assertTrue(entered.wait(10))
            try:
                replay = pool.submit(click).result(timeout=10)
                self.assertEqual(replay["state"], "SENDING")
            finally:
                release.set()
            completed = first.result(timeout=10)
        self.assertEqual(replay["id"], completed["id"])
        self.assertEqual(len([p for p, _ in self.fake.calls if p.endswith("receiveTask")]), 1)

    def test_auto_switch_pauses_already_prepared_jobs_and_resumes_once(self):
        self.save_profile()
        order_id = self.create_order(key="auto-switch-resume-checkout-0001")
        job = app.print_center.enqueue_auto(order_id)["job"]
        app.print_center.client.auto_enabled = False
        self.assertEqual(app.print_center.dispatch_auto_once(), [])
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "PREPARED")
        self.assertEqual(self.fake.calls, [])
        app.print_center.client.auto_enabled = True
        app.print_center.client.enabled = False
        self.assertEqual(app.print_center.dispatch_auto_once(), [])
        self.assertEqual(self.fake.calls, [])
        app.print_center.client.enabled = True
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "auto-switch-resumed", "status": 0}}
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "QUEUED")
        self.assertEqual(len([p for p, _ in self.fake.calls if p.endswith("receiveTask")]), 1)

    def test_db_disconnects_at_send_boundaries_do_not_duplicate_vendor_submission(self):
        from httpx import RemoteProtocolError

        self.save_profile()
        order_id = self.create_order()
        service = app.print_center
        job = service.enqueue_auto(order_id)["job"]
        self.fake.responses["/api/Device/receiveTask"] = {"code": 0, "data": {"taskid": "accepted-once"}}
        claim, check, patch = service.store.claim_send_if_safe, service._check_send_order, service.store.patch_job
        checks = 0
        def lost_claim(*args, **kwargs):
            self.assertTrue(claim(*args, **kwargs)["ok"])
            raise RemoteProtocolError("lost committed claim response")
        def interrupted_read(*args):
            nonlocal checks
            checks += 1
            if checks == 2:
                raise RemoteProtocolError("post-claim read disconnected")
            return check(*args)
        def lost_ack(*args, **kwargs):
            row = patch(*args, **kwargs)
            if row and row.get("vendor_taskid"):
                raise RemoteProtocolError("lost committed receipt response")
            return row
        with mock.patch.object(service.store, "claim_send_if_safe", side_effect=lost_claim), \
                mock.patch.object(service, "_check_send_order", side_effect=interrupted_read), \
                mock.patch.object(service.store, "patch_job", side_effect=lost_ack):
            service.dispatch_auto_once()
            service.dispatch_auto_once()
        self.assertEqual(checks, 3)
        self.assertEqual(service.store.job(job["id"])["state"], "QUEUED")
        self.assertEqual(service.store.request(service._auto_key("send", job["id"]))["status"], "COMPLETED")
        self.assertEqual([path for path, _ in self.fake.calls], ["/api/Device/receiveTask"])

    def test_prepared_auto_job_sends_when_outbox_recovery_temporarily_fails(self):
        """A failed outbox read must not block an already validated prepared job."""
        self.save_profile()
        order_id = self.create_order(key="auto-isolated-recovery-failure-0001")
        job = app.print_center.enqueue_auto(order_id)["job"]
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "prepared-after-outbox-outage", "status": 0}}
        with mock.patch.object(app.print_center, "recover_auto_handoffs_once",
                               side_effect=RuntimeError("fixture commerce outage")):
            app.print_center.dispatch_auto_once()
            app.print_center.dispatch_auto_once()
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "QUEUED")
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path.endswith("receiveTask")]), 1)

    def test_order_history_filters_pagination_and_exact_print_lookup(self):
        # Rows beyond the recent 200 must remain reachable without changing commerce state.
        with app.commerce.store.connection() as db:
            for index in range(205):
                row = dict(id=f'HIST-{index:03d}', customer_name='老客人' if index == 0 else '客人',
                           model_id=app.DEFAULT_SHOP_DATA['models'][0]['id'],
                           style_id=app.DEFAULT_SHOP_DATA['styles'][0]['id'],
                           model_name='iPhone 13', style_name='晶彩', payment_method='現金',
                           status='待處理' if index == 0 else '已完成',
                           created_at_unix=1700000000 + index, print_path='fixture.png')
                db.execute('INSERT INTO orders (id,value) VALUES (?,?)', (row['id'], json.dumps(row)))
            db.commit()
        page1 = self.client.get('/api/admin/get_orders?limit=200&date_from=2023-11-14&date_to=2023-11-15').get_json()
        self.assertEqual(len(page1['data']), 200)
        self.assertTrue(page1['has_more'])
        page2 = self.client.get('/api/admin/get_orders?limit=200&offset=200&before=' + str(page1['before'])).get_json()
        self.assertIn('HIST-000', [row['order_id'] for row in page2['data']])
        search = self.client.get('/api/admin/get_orders?q=%E8%80%81%E5%AE%A2%E4%BA%BA').get_json()
        self.assertEqual([row['order_id'] for row in search['data']], ['HIST-000'])
        self.assertEqual(self.client.get('/api/admin/get_orders?status=作廢').get_json()['data'], [])
        exact = self.client.get('/api/admin/print/jobs?order_id=HIST-000').get_json()
        self.assertEqual([row['order_id'] for row in exact['rows']], ['HIST-000'])
        self.assertIsNone(exact['rows'][0]['job'])
        pending_search = self.client.get('/api/admin/get_orders?q=%E5%BE%85%E8%99%95%E7%90%86').get_json()
        self.assertIn('HIST-000', [row['order_id'] for row in pending_search['data']])
        completed_search = self.client.get('/api/admin/get_orders?q=%E5%B7%B2%E5%AE%8C%E6%88%90').get_json()
        self.assertTrue(any(row['order_id'].startswith('HIST-') for row in completed_search['data']))

    def test_order_last_good_cache_is_isolated_by_full_query(self):
        with supabase_resilience._LOCK:
            supabase_resilience._LAST_RESPONSE.clear()
        def cache_key(query):
            with app.app.test_request_context('/api/admin/get_orders?' + query):
                return supabase_resilience._response_cache_key('admin_get_orders')
        key_a = cache_key('q=A&limit=200&offset=0&before=123')
        key_b = cache_key('q=B&limit=200&offset=0&before=123')
        key_page2 = cache_key('q=A&limit=200&offset=200&before=123')
        key_exact_a = cache_key('order_id=ORDER-A&limit=200&offset=0&before=123')
        key_exact_b = cache_key('order_id=ORDER-B&limit=200&offset=0&before=123')
        response = app.app.response_class('{"status":"success","data":["A"]}', status=200, mimetype='application/json')
        supabase_resilience._remember_response(key_a, response)
        self.assertIsNotNone(supabase_resilience._stale_response(key_a))
        self.assertIsNone(supabase_resilience._stale_response(key_b))
        self.assertIsNone(supabase_resilience._stale_response(key_page2))
        supabase_resilience._remember_response(key_exact_a, response)
        self.assertIsNone(supabase_resilience._stale_response(key_exact_b))
        with supabase_resilience._LOCK:
            supabase_resilience._LAST_RESPONSE.clear()

    def post(self, action, payload, key=None):
        idem = key or ("print-" + uuid.uuid4().hex)
        return self.client.post("/api/admin/print/" + action, json={**payload, "idempotency_key": idem}, headers={"Idempotency-Key": idem})

    def shop_snapshot(self):
        payload = self.client.get('/api/shop_data').get_json()
        return payload['data'], payload['version']

    def save_profile(self):
        shop, version = self.shop_snapshot()
        sku = next(s for s in app.commerce.read()["skus"] if s["id"] == self.sku_id)
        model_id, style_id = sku["model_id"], sku["style_id"]
        model = next(item for item in shop["models"] if item["id"] == model_id)
        model.setdefault("case_profiles", {})[style_id] = {
            "preview_mask_img": "fixture://preview.png", "print_line_img": "fixture://print.png",
            "print_w": 80, "print_h": 160, "print_x": 1.5, "print_y": 2.5, "print_angle": 0,
        }
        response = self.client.post("/api/admin/print/model-profiles", json={
            "model_id": model_id, "style_id": style_id,
            "shop_data": shop, "expected_version": version,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    def add_color_sku(self, color):
        shop, version = self.shop_snapshot()
        model_id = app.DEFAULT_SHOP_DATA["models"][0]["id"]
        style_id = app.DEFAULT_SHOP_DATA["styles"][0]["id"]
        style = next(row for row in shop["styles"] if row["id"] == style_id)
        mapping = style.get("model_colors") if isinstance(style.get("model_colors"), dict) else {}
        colors = list(mapping.get(model_id) or style.get("colors") or [])
        if color not in colors:
            colors.append(color)
        style["model_colors"] = {**mapping, model_id: colors}
        saved = self.client.post("/api/admin/save_shop_data", json={
            "data": shop, "expected_version": version,
        })
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        synced = self.client.post("/api/admin/commerce_sync_skus")
        self.assertEqual(synced.status_code, 200, synced.get_data(as_text=True))
        return next(row for row in app.commerce.read()["skus"]
                    if row["model_id"] == model_id and row["style_id"] == style_id
                    and row["color"] == color)

    def prepare(self, key=None):
        response = self.post("prepare", {"order_id": self.order_id}, key)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["job"]

    def send(self, job_id, key=None, taskid="task-fixture"):
        self.fake.responses["/api/Device/receiveTask"] = {"code": 0, "data": {"taskid": taskid, "status": 0}}
        return self.post("send", {"job_id": job_id}, key)

    def retry(self, job_id, key=None):
        return self.post("retry", {"job_id": job_id}, key)

    def callback(self, taskid, status, msg="fixture", valid=True):
        nonce = "cb-" + __import__("hashlib").sha256(f"{taskid}|{status}|{msg}".encode()).hexdigest()[:16]
        payload = {"device_id": "device-fixture", "once": nonce, "time": "1700000001", "taskid": taskid, "status": str(status), "msg": msg}
        payload["sign"] = yun_sign(payload["device_id"], "fake-key-never-production" if valid else "wrong", payload["once"], payload["time"])
        return self.client.post("/api/print/callback", json=payload)

    def test_sign_is_deterministic_and_exact(self):
        self.assertEqual(yun_sign("d", "k", "n", "1700000000"), "aeb1780269af57550e7157aa07203c61")

    def test_prepare_is_idempotent_and_one_active_job_per_order(self):
        self.save_profile()
        key = "prepare-fixed-00000001"
        first = self.prepare(key)
        second = self.prepare(key)
        third = self.prepare("prepare-fixed-00000002")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["id"], third["id"])
        self.assertEqual(len(app.print_center.store.list_jobs()), 1)

    def test_retry_failed_and_canceled_create_new_prepared_attempt(self):
        self.save_profile()
        for terminal in ("FAILED", "CANCELED"):
            order_id = self.order_id if terminal == "FAILED" else self.create_order()
            old = self.prepare() if order_id == self.order_id else self.post(
                "prepare", {"order_id": order_id}).get_json()["job"]
            app.print_center.store.patch_job(old["id"], {
                "state": terminal, "vendor_taskid": "old-task-" + terminal,
                "vendor_raw_status": "old-raw", "last_error": "old-error",
            })
            response = self.retry(old["id"], "retry-" + terminal.lower() + "-0001")
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            new = response.get_json()["job"]
            self.assertNotEqual(new["id"], old["id"])
            self.assertEqual((new["attempt_no"], new["state"], new["vendor_taskid"]),
                             (2, "PREPARED", None))
            stored_new = app.print_center.store.job(new["id"])
            stored_old = app.print_center.store.job(old["id"])
            self.assertNotEqual(stored_new["artwork_token_nonce"], stored_old["artwork_token_nonce"])
            preserved = app.print_center.store.job(old["id"])
            self.assertEqual((preserved["state"], preserved["vendor_taskid"], preserved["last_error"]),
                             (terminal, "old-task-" + terminal, "old-error"))
        self.assertFalse(any(path in ("/api/Device/receiveTask", "/api/Device/startPrint", "/api/Device/pushPrint")
                             for path, _ in self.fake.calls))

    def _unknown_accepted_job(self, *, taskid="operator-old-task"):
        """An accepted vendor task disappears from pending queue, without callback."""
        self.save_profile()
        job = self.prepare()
        sent = self.send(job["id"], taskid=taskid)
        self.assertEqual(sent.status_code, 200, sent.get_data(as_text=True))
        self.fake.responses["/api/Device/getAllTasks"] = {
            "code": 0, "data": {"list": []}}
        reconciled = self.post("reconcile", {"job_id": job["id"]})
        self.assertEqual(reconciled.status_code, 200, reconciled.get_data(as_text=True))
        current = app.print_center.store.job(job["id"])
        self.assertEqual((current["state"], current["vendor_taskid"]), ("UNKNOWN", taskid))
        self.assertEqual(current["reconcile_count"], 1)
        return current

    def test_manual_missing_unknown_creates_one_audited_retry_without_new_order(self):
        old = self._unknown_accepted_job()
        before_order = copy.deepcopy(app.commerce.store.order(self.order_id))
        before_commerce = copy.deepcopy(app.commerce.read())
        confirms = {
            "job_id": old["id"],
            "vendor_taskid": old["vendor_taskid"],
            "operator_confirmation": "VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT",
        }
        # Ordinary retry cannot be used as a shortcut through UNKNOWN.
        blocked = self.retry(old["id"])
        self.assertEqual(blocked.get_json()["code"], "RECONCILE_REQUIRED")
        key = "operator-missing-confirm-0001"
        result = self.post("manual-missing-retry", confirms, key=key)
        self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
        new = result.get_json()["job"]
        self.assertEqual((new["attempt_no"], new["state"], new["vendor_taskid"]),
                         (2, "PREPARED", None))
        stored_old = app.print_center.store.job(old["id"])
        self.assertEqual((stored_old["state"],stored_old["vendor_taskid"],stored_old["ambiguous_operation"]),
                         ("CANCELED", old["vendor_taskid"], "operator_confirmed_missing"))
        event = app.print_center.store.event("print_events", "operator-missing:"+key)
        self.assertEqual((event["event_type"], event["payload_json"]["vendor_taskid"]),
                         ("OPERATOR_CONFIRMED_MISSING", old["vendor_taskid"]))
        self.assertEqual(app.commerce.store.order(self.order_id), before_order)
        self.assertEqual(app.commerce.read(), before_commerce)
        self.assertEqual([x["id"] for x in app.print_center.store.jobs_for_order(self.order_id)],
                         [new["id"], old["id"]])

        # The confirmation endpoint never calls receiveTask or startPrint.
        remote_calls = [path for path, _ in self.fake.calls if path=="/api/Device/receiveTask"]
        self.assertEqual(len(remote_calls), 1)
        self.assertFalse(any(path in ("/api/Device/startPrint","/api/Device/pushPrint") for path,_ in self.fake.calls))
        replay = self.post("manual-missing-retry", confirms, key=key)
        self.assertEqual(replay.get_json()["job"]["id"], new["id"])
        self.assertEqual(len(app.print_center.store.jobs_for_order(self.order_id)), 2)

        sent = self.send(new["id"],key="operator-second-send-0001",taskid="operator-new-task")
        self.assertEqual(sent.status_code, 200, sent.get_data(as_text=True))
        self.assertEqual(sent.get_json()["job"]["vendor_taskid"],"operator-new-task")
        self.assertEqual(len([p for p,_ in self.fake.calls if p=="/api/Device/receiveTask"]), 2)
        self.assertEqual(app.commerce.read(), before_commerce)

    def test_manual_missing_retry_crash_after_audit_is_resumable_by_same_key(self):
        old=self._unknown_accepted_job(taskid="operator-crash-resume-old")
        payload={"job_id":old["id"],"vendor_taskid":old["vendor_taskid"],
                 "operator_confirmation":"VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"}
        key="operator-crash-resume-key-0001"
        with mock.patch.object(app.print_center,"_create_prepared_attempt",
                               side_effect=RuntimeError("fixture crash after operator audit")):
            first=self.post("manual-missing-retry",payload,key=key)
        self.assertEqual((first.status_code,first.get_json()["code"]),(503,"PRINT_UNAVAILABLE"))
        self.assertEqual(app.print_center.store.job(old["id"])["state"],"CANCELED")
        event=app.print_center.store.event("print_events","operator-missing:"+key)
        self.assertEqual(event["payload_json"]["vendor_taskid"],old["vendor_taskid"])
        self.assertEqual(len(app.print_center.store.jobs_for_order(self.order_id)),1)
        # A same-key replay uses persisted audit rather than requiring another
        # vendor decision or creating multiple attempts.
        self.fake.responses["/api/Device/getAllTasks"]={"code":0,"data":{"list":[]}}
        again=self.post("manual-missing-retry",payload,key=key)
        self.assertEqual(again.status_code,200,again.get_data(as_text=True))
        latest=again.get_json()["job"]
        self.assertEqual((latest["attempt_no"],latest["state"]),(2,"PREPARED"))
        self.assertEqual(len(app.print_center.store.jobs_for_order(self.order_id)),2)
        replay=self.post("manual-missing-retry",payload,key=key)
        self.assertEqual(replay.get_json()["job"]["id"],latest["id"])

    def test_manual_missing_unknown_requires_auth_attestation_and_exact_taskid(self):
        old = self._unknown_accepted_job()
        payload={"job_id":old["id"],"vendor_taskid":old["vendor_taskid"],
                 "operator_confirmation":"VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"}
        with self.client.session_transaction() as session:
            session.pop("logged_in",None)
        forbidden = self.post("manual-missing-retry",payload)
        self.assertEqual(forbidden.status_code,401)
        with self.client.session_transaction() as session:
            session["logged_in"]=True

        for details in (
            {**payload,"vendor_taskid":"not-the-old-task"},
            {**payload,"operator_confirmation":""},
            {**payload,"operator_confirmation":"YES"},
        ):
            result=self.post("manual-missing-retry",details)
            self.assertIn(result.status_code,(400,409),result.get_data(as_text=True))
        self.assertEqual(app.print_center.store.job(old["id"])["state"],"UNKNOWN")
        self.assertIsNone(app.print_center.store.latest_job(self.order_id)["completed_at"])

    def test_manual_missing_unknown_refuses_vendor_match_and_malformed_or_failed_lookup(self):
        old=self._unknown_accepted_job()
        payload={"job_id":old["id"],"vendor_taskid":old["vendor_taskid"],
                 "operator_confirmation":"VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"}
        for response in (
            {"code":0,"data":{"list":[{"taskid":old["vendor_taskid"],"status":0}]}},
            {"code":0,"data":{"list":[{"order_id":vendor_order_identity(old),"status":0}]}},
        ):
            self.fake.responses["/api/Device/getAllTasks"]=response
            result=self.post("manual-missing-retry",payload)
            self.assertEqual((result.status_code,result.get_json()["code"]),
                             (409,"VENDOR_TASK_STILL_EXISTS"))
        for malformed_data in (
            {"status":0},
            {"list":"invalid"},
            {"list":[None]},
            {"list":[{}]},
            {"list":[{"unexpected":"value"}]},
            {"data":{"rows":[None]}},
        ):
            self.fake.responses["/api/Device/getAllTasks"]={"code":0,"data":malformed_data}
            malformed=self.post("manual-missing-retry",payload)
            self.assertEqual((malformed.status_code,malformed.get_json()["code"]),
                             (503,"RECONCILE_FAILED"),malformed_data)
        self.fake.responses["/api/Device/getAllTasks"]={"code":3}
        rejected=self.post("manual-missing-retry",payload)
        self.assertEqual((rejected.status_code,rejected.get_json()["code"]),
                         (503,"RECONCILE_FAILED"))
        self.assertEqual(app.print_center.store.job(old["id"])["state"],"UNKNOWN")
        self.assertIsNone(app.print_center.store.event("print_events","operator-missing:do-not-exist"))

    def test_manual_missing_new_send_checks_old_vendor_task_again(self):
        old=self._unknown_accepted_job(taskid="operator-task-reappears")
        payload={"job_id":old["id"],"vendor_taskid":old["vendor_taskid"],
                 "operator_confirmation":"VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"}
        prepared=self.post("manual-missing-retry",payload,key="operator-verify-again-0001")
        self.assertEqual(prepared.status_code,200,prepared.get_data(as_text=True))
        new=prepared.get_json()["job"]
        before=len([path for path,_ in self.fake.calls if path=="/api/Device/receiveTask"])
        # Even if the operator's first lookup was empty, the old task may
        # reappear before the fresh send. Fail closed without vendor receive.
        self.fake.responses["/api/Device/getAllTasks"]={
            "code":0,"data":{"list":[{"taskid":old["vendor_taskid"],"status":0}]}}
        blocked=self.send(new["id"],key="operator-reappear-send-0001")
        self.assertEqual((blocked.status_code,blocked.get_json()["code"]),
                         (409,"VENDOR_TASK_STILL_EXISTS"))
        self.assertEqual(len([path for path,_ in self.fake.calls if path=="/api/Device/receiveTask"]),before)
        self.assertEqual(app.print_center.store.job(new["id"])["state"],"PREPARED")
        self.fake.responses["/api/Device/getAllTasks"]={
            "code":0,"data":{"list":[{"strange":"unparseable"}]}}
        malformed=self.send(new["id"],key="operator-reappear-malformed-0001")
        self.assertEqual((malformed.status_code,malformed.get_json()["code"]),
                         (503,"RECONCILE_FAILED"))
        self.assertEqual(len([path for path,_ in self.fake.calls if path=="/api/Device/receiveTask"]),before)
        # Once the operator rechecks and the cloud list is definitively empty,
        # the existing send safety RPC still decides whether dispatch is safe.
        self.fake.responses["/api/Device/getAllTasks"]={"code":0,"data":{"list":[]}}
        delivered=self.send(new["id"],key="operator-reappear-send-0002",taskid="operator-new-task")
        self.assertEqual(delivered.status_code,200,delivered.get_data(as_text=True))
        self.assertEqual(len([path for path,_ in self.fake.calls if path=="/api/Device/receiveTask"]),before+1)

    def test_manual_missing_unknown_late_physical_callback_blocks_new_send(self):
        old=self._unknown_accepted_job(taskid="manual-late-physical")
        payload={"job_id":old["id"],"vendor_taskid":old["vendor_taskid"],
                 "operator_confirmation":"VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"}
        result=self.post("manual-missing-retry",payload,key="late-physical-confirm-0001")
        self.assertEqual(result.status_code,200,result.get_data(as_text=True))
        new=result.get_json()["job"]
        callback=self.callback(old["vendor_taskid"],1,"old task actually printing")
        self.assertEqual(callback.status_code,200,callback.get_data(as_text=True))
        old_updated=app.print_center.store.job(old["id"])
        latest=app.print_center.store.job(new["id"])
        self.assertTrue(old_updated["started_at"])
        self.assertEqual(latest["ambiguous_operation"],"prior_attempt_activity")
        before=len([p for p,_ in self.fake.calls if p=="/api/Device/receiveTask"])
        blocked=self.send(new["id"],key="late-blocked-send-0001")
        self.assertEqual((blocked.status_code,blocked.get_json()["code"]),
                         (409,"REPRINT_REQUIRED"))
        self.assertEqual(len([p for p,_ in self.fake.calls if p=="/api/Device/receiveTask"]),before)

    def test_retry_state_rules_void_and_preflight_fail_closed(self):
        self.save_profile()
        expectations = {
            "UNKNOWN": "RECONCILE_REQUIRED", "QUEUED": "BAD_PRINT_STATE",
            "SENDING": "BAD_PRINT_STATE", "STARTING": "BAD_PRINT_STATE",
            "CANCELING": "BAD_PRINT_STATE", "PREPARED": "BAD_PRINT_STATE",
            "PRINTING": "REPRINT_REQUIRED", "COMPLETED": "REPRINT_REQUIRED",
        }
        for state, code in expectations.items():
            order_id = self.create_order()
            job = self.post("prepare", {"order_id": order_id}).get_json()["job"]
            app.print_center.store.patch_job(job["id"], {"state": state})
            response = self.retry(job["id"])
            self.assertEqual(response.get_json()["code"], code, state)

        order_id = self.create_order()
        job = self.post("prepare", {"order_id": order_id}).get_json()["job"]
        app.print_center.store.patch_job(job["id"], {"state": "FAILED"})
        self.assertEqual(self.client.post("/api/admin/order_action", json={
            "order_id": order_id, "action": "void", "idempotency_key": "void-retry-00000001"
        }).status_code, 200)
        self.assertEqual(self.retry(job["id"]).get_json()["code"], "VOID_ORDER")

        order_id = self.create_order()
        job = self.post("prepare", {"order_id": order_id}).get_json()["job"]
        app.print_center.store.patch_job(job["id"], {"state": "FAILED"})
        with mock.patch.object(app.print_center, "_materialize_sku_profile", return_value=None):
            response = self.retry(job["id"])
        self.assertEqual(response.get_json()["code"], "PROFILE_MISSING")

        _, _, legacy = self.create_legacy_job("FAILED")
        self.assertEqual(self.retry(legacy["id"]).get_json()["code"], "SKU_BINDING_REQUIRED")

        order_id = self.create_order()
        job = self.post("prepare", {"order_id": order_id}).get_json()["job"]
        app.print_center.store.patch_job(job["id"], {"state": "FAILED"})
        (Path(app.SAVE_DIR) / app.commerce.store.order(order_id)["print_path"]).unlink()
        self.assertEqual(self.retry(job["id"]).get_json()["code"], "PRINT_FILE_MISSING")

    def test_retry_idempotency_and_concurrency_create_only_one_active_attempt(self):
        self.save_profile();old = self.prepare()
        app.print_center.store.patch_job(old["id"], {"state": "FAILED"})
        key = "retry-same-key-0001"
        first = self.retry(old["id"], key).get_json()["job"]
        second = self.retry(old["id"], key).get_json()["job"]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len([j for j in app.print_center.store.list_jobs() if j["order_id"] == self.order_id]), 2)

        other = self.create_order()
        prior = self.post("prepare", {"order_id": other}).get_json()["job"]
        app.print_center.store.patch_job(prior["id"], {"state": "FAILED"})
        def run(index):
            try:
                return app.print_center.retry(prior["id"], f"retry-concurrent-{index:08d}")["id"]
            except print_center.PrintError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(run, range(2)))
        successful = [value for value in ids if value not in ("ACTIVE_PRINT_JOB", "STALE_PRINT_ATTEMPT")]
        self.assertEqual(len(set(successful)), 1)
        self.assertTrue(all(value == successful[0] or value in ("ACTIVE_PRINT_JOB", "STALE_PRINT_ATTEMPT") for value in ids))
        jobs = [j for j in app.print_center.store.list_jobs() if j["order_id"] == other]
        self.assertEqual([(j["attempt_no"], j["state"]) for j in sorted(jobs, key=lambda x:x["attempt_no"])],
                         [(1, "FAILED"), (2, "PREPARED")])
        self.assertFalse(any(path in ("/api/Device/receiveTask", "/api/Device/startPrint", "/api/Device/pushPrint")
                             for path, _ in self.fake.calls))

    def test_missing_credentials_and_missing_profile_fail_closed(self):
        response = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "PRODUCTION_STYLE_NOT_CONFIGURED"))
        self.assertEqual(app.print_center.store.list_jobs(), [])
        self.save_profile()
        job = self.prepare()
        app.print_center.client = YunPrintClient(env={"CI": "true"})
        response = self.send(job["id"])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["code"], "VENDOR_NOT_READY")
        app.print_center.store.patch_job(job["id"], {"state": "QUEUED", "vendor_taskid": "fixture-disabled"})
        response = self.post("start", {"job_id": job["id"]})
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "DESKTOP_MANUAL_CONFIRMATION"))
        self.assertFalse(any(path == "/api/Device/startPrint" for path, _ in self.fake.calls))

    def test_enabled_vendor_requires_explicit_https_url_and_token_secret(self):
        self.save_profile();job = self.prepare()
        os.environ.pop("PRINT_ARTWORK_TOKEN_SECRET", None)
        os.environ.pop("PRINT_PUBLIC_BASE_URL", None)
        dashboard = self.client.get("/api/admin/print/jobs").get_json()
        self.assertFalse(dashboard["vendor_ready"])
        response = self.send(job["id"])
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "VENDOR_NOT_READY"))
        app.print_center.store.patch_job(job["id"], {"state": "QUEUED", "vendor_taskid": "secure-config-task"})
        response = self.post("start", {"job_id": job["id"]})
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "DESKTOP_MANUAL_CONFIRMATION"))
        self.assertFalse(any(path in ("/api/Device/receiveTask", "/api/Device/startPrint") for path, _ in self.fake.calls))

    def test_vendor_artwork_token_is_job_scoped_png_and_revoked_terminal(self):
        self.assertEqual(
            self.client.get("/api/print/artwork/not-a-uuid/not-a-token").status_code,
            404,
        )
        self.save_profile();job = self.prepare()
        expiry = (print_center.datetime.now(print_center.timezone.utc) + print_center.timedelta(hours=1)).isoformat()
        stored = app.print_center.store.patch_job(job["id"], {"artwork_token_expires_at": expiry})
        token = app.print_center.artwork_token(stored)
        good = self.client.get(f"/api/print/artwork/{job['id']}/{token}")
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.mimetype, "image/png")
        self.assertEqual(self.client.get(f"/api/print/artwork/{job['id']}/wrong-token").status_code, 404)
        app.print_center.store.patch_job(job["id"], {"state": "CANCELED"})
        self.assertEqual(self.client.get(f"/api/print/artwork/{job['id']}/{token}").status_code, 404)

    def test_receive_success_saves_task_and_profile_snapshot(self):
        self.save_profile();job = self.prepare()
        response = self.send(job["id"])
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        stored = app.print_center.store.job(job["id"])
        self.assertEqual((stored["state"], stored["vendor_taskid"], stored["width_mm"]), ("QUEUED", "task-fixture", 80.0))
        self.assertEqual((stored["channel"], stored["spot_color"]), ("1", ""))
        receives = [payload for path, payload in self.fake.calls if path == "/api/Device/receiveTask"]
        self.assertEqual(len(receives), 1)
        self.assertEqual(receives[0]["order_id"], vendor_order_identity(stored))
        self.assertEqual(receives[0]["channel"], "1")
        self.assertNotIn("spot_color", receives[0])
        self.assertFalse(any(path in ("/api/Device/startPrint", "/api/Device/pushPrint") for path, _ in self.fake.calls))
        self.assertNotIn("fake-key", str(stored))

    def test_retry_timeout_reconcile_binds_only_attempt_specific_vendor_task(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "old-attempt-task",
            "vendor_raw_status": "4", "last_error": "old failed",
        })
        retried = self.retry(old["id"], "retry-vendor-identity-0001").get_json()["job"]
        self.assertEqual(retried["attempt_no"], 2)
        self.fake.timeout_paths.add("/api/Device/receiveTask")
        sent = self.send(retried["id"], "send-retry-timeout-0001")
        self.assertEqual((sent.status_code, sent.get_json()["code"]), (503, "RECONCILE_REQUIRED"))
        receive = [payload for path, payload in self.fake.calls if path == "/api/Device/receiveTask"][-1]
        self.assertEqual(receive["order_id"], vendor_order_identity(retried))
        self.fake.timeout_paths.clear()
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [
            {"order_id": vendor_order_identity(old), "taskid": "old-attempt-task", "status": 4},
            {"order_id": vendor_order_identity(retried), "taskid": "new-attempt-task", "status": 0},
        ]}}
        response = self.post("reconcile", {"job_id": retried["id"]}, "reconcile-retry-attempt-0001")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        latest = app.print_center.store.job(retried["id"])
        preserved = app.print_center.store.job(old["id"])
        self.assertEqual((latest["state"], latest["vendor_taskid"]), ("QUEUED", "new-attempt-task"))
        self.assertEqual((preserved["state"], preserved["vendor_taskid"], preserved["last_error"]),
                         ("FAILED", "old-attempt-task", "old failed"))

    def test_legacy_reconcile_multiple_customer_order_candidates_stays_unknown(self):
        self.save_profile();job = self.prepare()
        app.print_center.store.patch_job(job["id"], {"state": "UNKNOWN", "ambiguous_operation": "receiveTask"})
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [
            {"order_id": self.order_id, "taskid": "legacy-one", "status": 0},
            {"order_id": self.order_id, "taskid": "legacy-two", "status": 4},
        ]}}
        response = self.post("reconcile", {"job_id": job["id"]}, "reconcile-legacy-ambiguous-0001")
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "RECONCILE_REQUIRED"))
        stored = app.print_center.store.job(job["id"])
        self.assertEqual((stored["state"], stored["vendor_taskid"], stored["ambiguous_operation"]),
                         ("UNKNOWN", None, "reconcile"))

    def test_reconcile_rejects_vendor_taskid_owned_by_another_attempt(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {"state": "FAILED", "vendor_taskid": "owned-task"})
        retried = self.retry(old["id"], "retry-taskid-collision-0001").get_json()["job"]
        app.print_center.store.patch_job(retried["id"], {"state": "UNKNOWN", "ambiguous_operation": "receiveTask"})
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [
            {"order_id": vendor_order_identity(retried), "taskid": "owned-task", "status": 0},
        ]}}
        response = self.post("reconcile", {"job_id": retried["id"]}, "reconcile-taskid-collision-0001")
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "RECONCILE_REQUIRED"))
        self.assertIsNone(app.print_center.store.job(retried["id"])["vendor_taskid"])

    def test_receive_timeout_locks_unknown_reconcile_recovers_without_resend(self):
        self.save_profile();job = self.prepare();self.fake.timeout_paths.add("/api/Device/receiveTask")
        key = "send-timeout-00000001"
        response = self.send(job["id"], key)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "UNKNOWN")
        response = self.send(job["id"], key)
        self.assertEqual(response.status_code, 200)
        receives = [c for c in self.fake.calls if c[0] == "/api/Device/receiveTask"]
        self.assertEqual(len(receives), 1)
        self.fake.timeout_paths.clear()
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [{"order_id": self.order_id, "taskid": "recovered-task", "status": 0}]}}
        response = self.post("reconcile", {"job_id": job["id"]})
        self.assertEqual(response.status_code, 200)
        stored = app.print_center.store.job(job["id"])
        self.assertEqual((stored["state"], stored["vendor_taskid"]), ("QUEUED", "recovered-task"))

    def test_start_endpoint_is_always_manual_confirmation_and_never_calls_vendor(self):
        self.save_profile();job = self.prepare();self.assertEqual(self.send(job["id"]).status_code, 200)
        key = "start-fixed-000000001"
        first = self.post("start", {"job_id": job["id"]}, key)
        second = self.post("start", {"job_id": job["id"]}, key)
        self.assertEqual((first.status_code, first.get_json()["code"]), (409, "DESKTOP_MANUAL_CONFIRMATION"))
        self.assertEqual((second.status_code, second.get_json()["code"]), (409, "DESKTOP_MANUAL_CONFIRMATION"))
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "QUEUED")
        self.assertFalse(any(path in ("/api/Device/startPrint", "/api/Device/pushPrint") for path, _ in self.fake.calls))

    def test_malformed_success_and_unconfirmed_cancel_become_unknown(self):
        with self.assertRaises(VendorAmbiguous):
            YunPrintClient._unpack({})
        self.save_profile();job = self.prepare()
        self.fake.responses["/api/Device/receiveTask"] = {}
        response = self.post("send", {"job_id": job["id"]})
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "RECONCILE_REQUIRED"))
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "UNKNOWN")
        app.print_center.store.patch_job(job["id"], {"state": "QUEUED", "vendor_taskid": "task-fixture", "ambiguous_operation": None})
        self.fake.responses["/api/Device/cancelTask"] = {"code": 0, "data": {}}
        response = self.post("cancel", {"job_id": job["id"]})
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "RECONCILE_REQUIRED"))
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "UNKNOWN")

    def test_stale_sending_and_canceling_can_reconcile_without_resend(self):
        self.save_profile();job = self.prepare()
        app.print_center.store.patch_job(job["id"], {"state": "SENDING"})
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [{"order_id": self.order_id, "taskid": "stale-task", "status": 0}]}}
        self.assertEqual(self.post("reconcile", {"job_id": job["id"]}).status_code, 200)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "QUEUED")
        app.print_center.store.patch_job(job["id"], {"state": "CANCELING"})
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": []}}
        self.assertEqual(self.post("reconcile", {"job_id": job["id"]}).status_code, 200)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "UNKNOWN")
        self.assertFalse(any(path in ("/api/Device/receiveTask", "/api/Device/cancelTask") for path, _ in self.fake.calls))

    def test_cancel_is_available_while_waiting_and_blocked_after_printing_callback(self):
        self.save_profile();job = self.prepare();self.assertEqual(self.send(job["id"], taskid="cancel-waiting").status_code, 200)
        self.fake.responses["/api/Device/cancelTask"] = {"code": 0, "data": {"status": 3}}
        self.assertEqual(self.post("cancel", {"job_id": job["id"]}).status_code, 200)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "CANCELED")
        cancel_calls = len([path for path, _ in self.fake.calls if path == "/api/Device/cancelTask"])

        self.order_id = self.create_order();job = self.prepare()
        self.assertEqual(self.send(job["id"], taskid="printing-task").status_code, 200)
        self.assertEqual(self.callback("printing-task", 1).status_code, 200)
        blocked = self.post("cancel", {"job_id": job["id"]})
        self.assertEqual((blocked.status_code, blocked.get_json()["code"]), (409, "BAD_PRINT_STATE"))
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "PRINTING")
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/cancelTask"]), cancel_calls)

    def test_callbacks_are_authenticated_idempotent_and_complete_order_safely(self):
        self.save_profile();job = self.prepare();self.assertEqual(self.send(job["id"]).status_code, 200)
        self.assertEqual(self.callback("task-fixture", 1).status_code, 200)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "PRINTING")
        bad = self.callback("task-fixture", 2, valid=False)
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "PRINTING")
        done = self.callback("task-fixture", 2, "done")
        duplicate = self.callback("task-fixture", 2, "done")
        self.assertFalse(done.get_json()["duplicate"])
        self.assertTrue(duplicate.get_json()["duplicate"])
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "COMPLETED")
        self.assertEqual(app.commerce.store.order(self.order_id)["status"], "已完成")
        # A delayed printing callback with a fresh auth tuple cannot downgrade a
        # verified completed job or its order.
        self.assertEqual(self.callback("task-fixture", 1, "delayed printing").status_code, 200)
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "COMPLETED")
        with app.print_center.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM print_events WHERE job_id=?", (job["id"],)).fetchone()[0], 3)

    def test_superseded_completed_callback_blocks_prepared_retry_and_all_entrypoints(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "late-completed-attempt",
            "vendor_raw_status": "4", "last_error": "first attempt failed",
        })
        latest = self.retry(old["id"], "retry-before-late-completed-0001").get_json()["job"]
        response = self.callback("late-completed-attempt", 2, "late completed")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        duplicate = self.callback("late-completed-attempt", 2, "late completed")
        self.assertTrue(duplicate.get_json()["duplicate"])

        preserved = app.print_center.store.job(old["id"])
        blocked = app.print_center.store.job(latest["id"])
        self.assertEqual((preserved["state"], preserved["vendor_raw_status"]), ("FAILED", "2"))
        self.assertTrue(preserved["completed_at"])
        self.assertEqual((blocked["state"], blocked["ambiguous_operation"]),
                         ("CANCELED", "prior_attempt_activity"))
        self.assertIn("重複打印", blocked["last_error"])
        for response in (
                self.send(blocked["id"], "send-after-prior-completed-0001"),
                self.retry(blocked["id"], "retry-after-prior-completed-0001"),
                self.post("prepare", {"order_id": self.order_id}, "prepare-after-prior-completed-0001")):
            self.assertEqual((response.status_code, response.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))

        # A later audit callback makes attempt #1's updated_at newer. Physical
        # evidence stays sticky and the dashboard still selects MAX(attempt).
        self.assertEqual(self.callback("late-completed-attempt", 4, "later failure audit").status_code, 200)
        self.assertEqual(app.print_center.store.job(old["id"])["vendor_raw_status"], "2")
        row = next(item for item in self.client.get("/api/admin/print/jobs").get_json()["rows"]
                   if item["order_id"] == self.order_id)
        self.assertEqual((row["job"]["id"], row["job"]["attempt_no"]), (latest["id"], 2))

    def test_superseded_printing_callback_is_audit_only_without_active_constraint_error(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "late-printing-attempt",
            "vendor_raw_status": "4",
        })
        latest = self.retry(old["id"], "retry-before-late-printing-0001").get_json()["job"]
        response = self.callback("late-printing-attempt", 1, "late printing")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        preserved = app.print_center.store.job(old["id"])
        blocked = app.print_center.store.job(latest["id"])
        self.assertEqual((preserved["state"], preserved["vendor_raw_status"]), ("FAILED", "1"))
        self.assertTrue(preserved["started_at"])
        self.assertEqual((blocked["state"], blocked["ambiguous_operation"]),
                         ("CANCELED", "prior_attempt_activity"))
        with app.print_center.store.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM print_events WHERE job_id=?", (old["id"],)
            ).fetchone()[0], 1)

    def test_superseded_callback_marks_sent_retry_unknown_without_vendor_cancel(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "late-after-retry-sent",
            "vendor_raw_status": "4",
        })
        latest = self.retry(old["id"], "retry-before-queued-0001").get_json()["job"]
        self.assertEqual(self.send(latest["id"], "send-new-attempt-0001", "new-attempt-task").status_code, 200)
        cancel_count = len([path for path, _ in self.fake.calls if path == "/api/Device/cancelTask"])
        response = self.callback("late-after-retry-sent", 1, "old attempt printing")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        latest = app.print_center.store.job(latest["id"])
        self.assertEqual((latest["state"], latest["ambiguous_operation"]),
                         ("UNKNOWN", "prior_attempt_activity"))
        self.assertIn("人工查核", latest["last_error"])
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/cancelTask"]),
                         cancel_count)
        self.assertEqual(app.print_center.store.job(old["id"])["state"], "FAILED")

        # COMPLETED evidence follows the same no-cancel UNKNOWN path.
        second_order = self.create_order()
        first = self.post("prepare", {"order_id": second_order}).get_json()["job"]
        first = app.print_center.store.patch_job(first["id"], {
            "state": "FAILED", "vendor_taskid": "late-completed-after-retry-sent",
            "vendor_raw_status": "4",
        })
        second = self.retry(first["id"], "retry-before-queued-completed-0001").get_json()["job"]
        self.assertEqual(self.send(second["id"], "send-new-completed-attempt-0001", "new-completed-task").status_code, 200)
        response = self.callback("late-completed-after-retry-sent", 2, "old attempt completed")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        second = app.print_center.store.job(second["id"])
        self.assertEqual((second["state"], second["ambiguous_operation"]),
                         ("UNKNOWN", "prior_attempt_activity"))
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/cancelTask"]),
                         cancel_count)

    def test_raw_physical_status_blocks_prepare_retry_and_send_even_if_state_failed(self):
        self.save_profile();job = self.prepare()
        app.print_center.store.patch_job(job["id"], {
            "state": "FAILED", "vendor_raw_status": "2",
        })
        for response in (
                self.retry(job["id"], "retry-raw-completed-0001"),
                self.post("prepare", {"order_id": self.order_id}, "prepare-raw-completed-0001")):
            self.assertEqual((response.status_code, response.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))
        # Exercise the send gate on a deliberately inconsistent legacy row.
        app.print_center.store.patch_job(job["id"], {"state": "PREPARED"})
        response = self.send(job["id"], "send-raw-completed-0001")
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (409, "REPRINT_REQUIRED"))
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))

    def test_started_at_is_sticky_evidence_after_later_failed_or_canceled_status(self):
        self.save_profile()
        for index, final_status in enumerate((4, 3)):
            order_id = self.order_id if index == 0 else self.create_order()
            job = (self.prepare() if index == 0 else
                   self.post("prepare", {"order_id": order_id}).get_json()["job"])
            taskid = f"sticky-started-{final_status}"
            self.assertEqual(self.send(job["id"], f"send-sticky-{final_status}-0001", taskid).status_code, 200)
            self.assertEqual(self.callback(taskid, 1, "physical start").status_code, 200)
            self.assertEqual(self.callback(taskid, final_status, "later terminal").status_code, 200)
            stored = app.print_center.store.job(job["id"])
            self.assertTrue(stored["started_at"])
            self.assertEqual(stored["state"], "FAILED" if final_status == 4 else "CANCELED")
            self.assertEqual(stored["vendor_raw_status"], str(final_status))
            for response in (
                    self.retry(job["id"], f"retry-sticky-{final_status}-0001"),
                    self.post("prepare", {"order_id": order_id}, f"prepare-sticky-{final_status}-0001")):
                self.assertEqual((response.status_code, response.get_json()["code"]),
                                 (409, "REPRINT_REQUIRED"))
            app.print_center.store.patch_job(job["id"], {"state": "PREPARED"})
            response = self.send(job["id"], f"resend-sticky-{final_status}-0001")
            self.assertEqual((response.status_code, response.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))

    def test_completed_at_is_sticky_evidence_even_when_state_and_raw_are_terminal_failure(self):
        self.save_profile();job = self.prepare()
        app.print_center.store.patch_job(job["id"], {
            "state": "FAILED", "vendor_raw_status": "4",
            "completed_at": print_center.utcnow(),
        })
        for response in (
                self.retry(job["id"], "retry-sticky-completed-at-0001"),
                self.post("prepare", {"order_id": self.order_id},
                          "prepare-sticky-completed-at-0001")):
            self.assertEqual((response.status_code, response.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))
        app.print_center.store.patch_job(job["id"], {"state": "PREPARED"})
        response = self.send(job["id"], "send-sticky-completed-at-0001")
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (409, "REPRINT_REQUIRED"))
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))

    def test_prior_activity_quarantine_survives_reconcile(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "quarantine-old-task",
        })
        latest = self.retry(old["id"], "retry-quarantine-0001").get_json()["job"]
        self.assertEqual(self.callback("quarantine-old-task", 1, "late printing").status_code, 200)
        quarantined = app.print_center.store.job(latest["id"])
        original_error = quarantined["last_error"]
        self.fake.responses["/api/Device/getAllTasks"] = {"code": 0, "data": {"list": [{
            "order_id": vendor_order_identity(quarantined),
            "taskid": "quarantine-discovered-task", "status": 1, "msg": "printing audit",
        }]}}
        response = self.post("reconcile", {"job_id": quarantined["id"]}, "reconcile-quarantine-0001")
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (503, "RECONCILE_REQUIRED"))
        after = app.print_center.store.job(quarantined["id"])
        self.assertEqual((after["state"], after["ambiguous_operation"], after["last_error"]),
                         ("CANCELED", "prior_attempt_activity", original_error))
        self.assertEqual((after["vendor_raw_status"], after["vendor_raw_message"]),
                         ("1", "printing audit"))
        self.assertTrue(after["started_at"])
        self.assertTrue(after["last_reconciled_at"])

    def test_reconcile_physical_timestamps_remain_sticky_after_later_terminal_status(self):
        self.save_profile()
        for index, final_status in enumerate((4, 3)):
            order_id = self.order_id if index == 0 else self.create_order()
            job = (self.prepare() if index == 0 else
                   self.post("prepare", {"order_id": order_id}).get_json()["job"])
            taskid = f"reconcile-sticky-started-{final_status}"
            self.assertEqual(
                self.send(job["id"], f"send-reconcile-sticky-{final_status}-0001", taskid).status_code,
                200)
            self.fake.responses["/api/Device/getAllTasks"] = {
                "code": 0, "data": {"list": [{
                    "order_id": vendor_order_identity(job), "taskid": taskid,
                    "status": 1, "msg": "printing from reconcile",
                }]}}
            reconciled = self.post(
                "reconcile", {"job_id": job["id"]},
                f"reconcile-sticky-start-{final_status}-0001")
            self.assertEqual(reconciled.status_code, 200, reconciled.get_data(as_text=True))
            self.assertTrue(app.print_center.store.job(job["id"])["started_at"])
            receive_count = len([path for path, _ in self.fake.calls
                                 if path == "/api/Device/receiveTask"])
            self.assertEqual(self.callback(taskid, final_status, "later terminal").status_code, 200)
            stored = app.print_center.store.job(job["id"])
            self.assertEqual(stored["state"], "FAILED" if final_status == 4 else "CANCELED")
            self.assertEqual(stored["vendor_raw_status"], str(final_status))
            self.assertTrue(stored["started_at"])
            for response in (
                    self.retry(job["id"], f"retry-reconcile-sticky-{final_status}-0001"),
                    self.post("prepare", {"order_id": order_id},
                              f"prepare-reconcile-sticky-{final_status}-0001")):
                self.assertEqual((response.status_code, response.get_json()["code"]),
                                 (409, "REPRINT_REQUIRED"))
            app.print_center.store.patch_job(job["id"], {"state": "PREPARED"})
            blocked_send = self.send(
                job["id"], f"resend-reconcile-sticky-{final_status}-0001")
            self.assertEqual((blocked_send.status_code, blocked_send.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))
            self.assertEqual(len([path for path, _ in self.fake.calls
                                  if path == "/api/Device/receiveTask"]), receive_count)

    def test_reconcile_completed_timestamp_is_sticky(self):
        self.save_profile();job = self.prepare()
        taskid = "reconcile-sticky-completed-task"
        self.assertEqual(self.send(job["id"], "send-reconcile-completed-0001", taskid).status_code, 200)
        self.fake.responses["/api/Device/getAllTasks"] = {
            "code": 0, "data": {"list": [{
                "order_id": vendor_order_identity(job), "taskid": taskid,
                "status": 2, "msg": "completed from reconcile",
            }]}}
        response = self.post(
            "reconcile", {"job_id": job["id"]}, "reconcile-completed-0001")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        completed = app.print_center.store.job(job["id"])
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertTrue(completed["completed_at"])
        completed_at = completed["completed_at"]
        self.fake.responses["/api/Device/getAllTasks"] = {
            "code": 0, "data": {"list": [{
                "order_id": vendor_order_identity(job), "taskid": taskid,
                "status": 4, "msg": "later failed audit",
            }]}}
        response = self.post(
            "reconcile", {"job_id": job["id"]}, "reconcile-completed-later-failed-0001")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        later = app.print_center.store.job(job["id"])
        self.assertEqual((later["state"], later["vendor_raw_status"]), ("FAILED", "4"))
        self.assertEqual(later["completed_at"], completed_at)
        for blocked in (
                self.retry(job["id"], "retry-reconcile-completed-0001"),
                self.post("prepare", {"order_id": self.order_id},
                          "prepare-reconcile-completed-0001")):
            self.assertEqual((blocked.status_code, blocked.get_json()["code"]),
                             (409, "REPRINT_REQUIRED"))

    def test_reconcile_vendor_query_race_cannot_clear_callback_quarantine(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "reconcile-race-old-task",
        })
        latest = self.retry(old["id"], "retry-reconcile-race-0001").get_json()["job"]
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "reconcile-race-new-task", "status": 0}}
        app.print_center.send(latest["id"], "send-reconcile-race-0001")
        query_started = __import__("threading").Event()
        vendor_may_return = __import__("threading").Event()

        def delayed_vendor_query():
            query_started.set()
            self.assertTrue(vendor_may_return.wait(5))
            return {"code": 0, "data": {"list": [{
                "order_id": vendor_order_identity(latest),
                "taskid": "reconcile-race-new-task", "status": 0, "msg": "queued",
            }]}}

        def invoke_reconcile():
            try:
                app.print_center.reconcile(latest["id"], "reconcile-race-0001")
            except print_center.PrintError as exc:
                return exc.code
            return "UNEXPECTED_SUCCESS"

        with mock.patch.object(app.print_center.client, "get_all_tasks",
                               side_effect=delayed_vendor_query):
            with ThreadPoolExecutor(max_workers=1) as pool:
                reconcile_future = pool.submit(invoke_reconcile)
                self.assertTrue(query_started.wait(5))
                updated, _ = app.print_center.task_callback({
                    "device_id": "device-fixture", "once": "reconcile-race-once",
                    "time": "1700000001", "taskid": "reconcile-race-old-task",
                    "status": "1", "msg": "late old attempt printing",
                    "sign": yun_sign("device-fixture", "fake-key-never-production",
                                     "reconcile-race-once", "1700000001"),
                })
                self.assertEqual(updated["state"], "FAILED")
                vendor_may_return.set()
                self.assertEqual(reconcile_future.result(timeout=10), "RECONCILE_REQUIRED")
        final = app.print_center.store.job(latest["id"])
        self.assertEqual((final["state"], final["ambiguous_operation"]),
                         ("UNKNOWN", "prior_attempt_activity"))
        self.assertIn("人工查核", final["last_error"])
        self.assertEqual((final["vendor_raw_status"], final["vendor_raw_message"]),
                         ("0", "queued"))

    def test_sqlite_order_lock_serializes_send_claim_and_superseded_callback(self):
        self.save_profile()
        for index in range(8):
            order_id = self.order_id if index == 0 else self.create_order()
            old = (self.prepare() if index == 0 else
                   self.post("prepare", {"order_id": order_id}).get_json()["job"])
            old = app.print_center.store.patch_job(old["id"], {
                "state": "FAILED", "vendor_taskid": f"race-old-{index}",
            })
            latest = self.retry(old["id"], f"retry-race-{index:04d}-0001").get_json()["job"]
            barrier = __import__("threading").Barrier(2)
            def claim_send():
                barrier.wait()
                return app.print_center.store.claim_send_if_safe(
                    latest["id"], nonce=f"race-nonce-{index}",
                    expires_at=print_center.utcnow(), device_id="race-device")
            def old_callback():
                barrier.wait()
                return app.print_center.store.apply_task_callback(old["id"], "1", "late physical")
            with ThreadPoolExecutor(max_workers=2) as pool:
                claimed, callback = list(pool.map(lambda fn: fn(), (claim_send, old_callback)))
            self.assertTrue(callback["superseded"])
            stored_old = app.print_center.store.job(old["id"])
            stored_latest = app.print_center.store.job(latest["id"])
            self.assertEqual((stored_old["state"], stored_old["vendor_raw_status"]), ("FAILED", "1"))
            self.assertTrue(stored_old["started_at"])
            self.assertIn(stored_latest["state"], ("CANCELED", "UNKNOWN"))
            self.assertEqual(stored_latest["ambiguous_operation"], "prior_attempt_activity")
            if not claimed["ok"]:
                self.assertEqual(claimed["code"], "REPRINT_REQUIRED")

    def test_callback_winning_order_lock_prevents_send_from_calling_vendor(self):
        self.save_profile();old = self.prepare()
        old = app.print_center.store.patch_job(old["id"], {
            "state": "FAILED", "vendor_taskid": "callback-wins-old-task",
        })
        latest = self.retry(old["id"], "retry-callback-wins-0001").get_json()["job"]
        claim_waiting = __import__("threading").Event()
        callback_committed = __import__("threading").Event()
        real_claim = app.print_center.store.claim_send_if_safe

        def delayed_claim(*args, **kwargs):
            claim_waiting.set()
            self.assertTrue(callback_committed.wait(5))
            return real_claim(*args, **kwargs)

        payload = {
            "device_id": "device-fixture", "once": "callback-wins-once",
            "time": "1700000001", "taskid": "callback-wins-old-task",
            "status": "1", "msg": "late physical before send claim",
        }
        payload["sign"] = yun_sign(
            payload["device_id"], "fake-key-never-production",
            payload["once"], payload["time"])

        def invoke_send():
            try:
                app.print_center.send(latest["id"], "send-callback-wins-0001")
            except print_center.PrintError as exc:
                return exc.code
            return "UNEXPECTED_SUCCESS"

        def invoke_callback():
            self.assertTrue(claim_waiting.wait(5))
            try:
                updated, _ = app.print_center.task_callback(payload)
                return updated
            finally:
                callback_committed.set()

        with mock.patch.object(app.print_center.store, "claim_send_if_safe",
                               side_effect=delayed_claim):
            with ThreadPoolExecutor(max_workers=2) as pool:
                send_future = pool.submit(invoke_send)
                callback_future = pool.submit(invoke_callback)
                callback_future.result(timeout=10)
                self.assertEqual(send_future.result(timeout=10), "REPRINT_REQUIRED")
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))
        blocked = app.print_center.store.job(latest["id"])
        self.assertEqual((blocked["state"], blocked["ambiguous_operation"]),
                         ("CANCELED", "prior_attempt_activity"))

    def test_complete_case_profile_materializes_missing_sku_on_prepare(self):
        dashboard = self.client.get("/api/admin/print/jobs").get_json()
        row = next(item for item in dashboard["rows"] if item["order_id"] == self.order_id)
        self.assertNotIn("profile_suggestion", row)
        self.assertEqual(dashboard["platform"]["print_area_mm"], {"width": 200, "height": 230})
        self.assertEqual(dashboard["platform"]["coordinate_origin"], "治具右下角")

        shop, version = self.shop_snapshot()
        model = next(item for item in shop["models"] if item["id"] == app.DEFAULT_SHOP_DATA["models"][0]["id"])
        style_id = app.DEFAULT_SHOP_DATA["styles"][0]["id"]
        model.setdefault("case_profiles", {})[style_id] = {
            "preview_mask_img": "fixture://preview.png", "print_line_img": "fixture://print.png",
            "print_w": 71.25, "print_h": 148.5, "print_x": 3.25, "print_y": 4.75,
        }
        app.local_save_json(app.DATA_FILE, shop)
        _, version = self.shop_snapshot()
        dashboard = self.client.get("/api/admin/print/jobs").get_json()
        row = next(item for item in dashboard["rows"] if item["order_id"] == self.order_id)
        self.assertFalse(row["profile_available"])
        self.assertIsNone(row["profile"])
        prepared = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual(prepared.status_code, 200, prepared.get_data(as_text=True))
        job = prepared.get_json()["job"]
        self.assertTrue(job["profile_complete"])
        profile = app.print_center.store.profile(self.sku_id)
        self.assertEqual(
            (profile["width_mm"], profile["height_mm"], profile["left_mm"], profile["top_mm"]),
            (71.25, 148.5, 3.25, 4.75),
        )

    def test_model_style_save_syncs_matching_active_colors_only_and_preserves_commerce(self):
        data = app.commerce.read()
        model_id = app.DEFAULT_SHOP_DATA["models"][0]["id"]
        style_id = "style_color"
        model_skus = [row for row in data["skus"] if row["model_id"] == model_id and row["style_id"] == style_id]
        self.assertGreater(len(model_skus), 2)
        inactive = model_skus[-1]
        inactive["active"] = False
        self.assertTrue(app.commerce.store.commit(int(data["revision"]), data))
        active = [row for row in app.commerce.read()["skus"]
                  if row["model_id"] == model_id and row["style_id"] == style_id and row["active"]]
        app.print_center.store.save_profile({
            "sku_id": active[0]["id"], "width_mm": 1, "height_mm": 2,
            "left_mm": 3, "top_mm": 4, "copies": 3, "spot_color": "old",
            "channel": "9", "angle": 5,
        })
        other = next(row for row in app.commerce.read()["skus"]
                     if row["model_id"] == model_id and row["style_id"] != style_id)
        app.print_center.store.save_profile({
            "sku_id": other["id"], "width_mm": 61, "height_mm": 121,
            "left_mm": 6, "top_mm": 7, "copies": 2, "spot_color": "",
            "channel": "1", "angle": 8,
        })
        other_before = app.print_center.store.profile(other["id"])
        commerce_before = app.commerce.read()
        shop, version = self.shop_snapshot()
        model = next(row for row in shop["models"] if row["id"] == model_id)
        model.setdefault("case_profiles", {})[style_id] = {
            "preview_mask_img": "fixture://color-preview.png", "print_line_img": "fixture://color-print.png",
            "print_w": 72.5, "print_h": 149.25, "print_x": 2.75, "print_y": 4.5, "print_angle": 1.5,
        }
        response = self.client.post("/api/admin/print/model-profiles", json={
            "model_id": model_id, "style_id": style_id,
            "shop_data": shop, "expected_version": version,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["synced_skus"], len(active))
        for sku in active:
            profile = app.print_center.store.profile(sku["id"])
            self.assertEqual((profile["width_mm"], profile["height_mm"], profile["left_mm"], profile["top_mm"], profile["angle"]),
                             (72.5, 149.25, 2.75, 4.5, 1.5))
            self.assertEqual((profile["channel"], profile["spot_color"]), ("1", ""))
        self.assertEqual(app.print_center.store.profile(active[0]["id"])["copies"], 3)
        self.assertIsNone(app.print_center.store.profile(inactive["id"]))
        self.assertEqual(app.print_center.store.profile(other["id"]), other_before)
        self.assertEqual(app.commerce.read(), commerce_before)

    def test_new_model_save_materializes_skus_profiles_and_allows_checkout(self):
        shop, version = self.shop_snapshot()
        style_id = shop['styles'][0]['id']
        model = dict(id='new-model-save-fixture', name='新型號', brand=shop['brands'][0], status=True,
                     case_profiles={style_id: dict(preview_mask_img='fixture://preview.png',
                         print_line_img='fixture://print.png', print_w=70, print_h=140,
                         print_x=2, print_y=3, print_angle=0)})
        shop['models'].append(model)
        before = app.commerce.read()
        for _ in range(2):
            response = self.client.post('/api/admin/print/model-profiles', json=dict(
                model_id=model['id'], style_id=style_id, shop_data=shop, expected_version=version))
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            version = response.get_json()['version']
        after = app.commerce.read()
        self.assertEqual([s for s in after['skus'] if s['model_id'] != model['id']], before['skus'])
        self.assertEqual(after['inventory_ledger'], before['inventory_ledger'])
        new_skus = [s for s in after['skus'] if s['model_id'] == model['id'] and s['style_id'] == style_id]
        self.assertTrue(new_skus)
        self.assertEqual(len({s['id'] for s in after['skus']}), len(after['skus']))
        for sku in new_skus:
            self.assertEqual(app.print_center.store.profile(sku['id'])['width_mm'], 70)
        persisted = self.client.get('/api/shop_data').get_json()['data']
        self.assertEqual(sum(m['id'] == model['id'] for m in persisted['models']), 1)
        order = self.client.post('/api/create_order', json=dict(
            idempotency_key='new-model-checkout', model_id=model['id'], style_id=style_id,
            color_name=new_skus[0]['color'], quantity=1, customer_name='新型號測試',
            payment_method='現金', print_file=PNG, mockup_file=PNG, design_json={}))
        self.assertEqual(order.status_code, 200, order.get_data(as_text=True))

    def test_model_sku_sync_failure_is_partial_and_retryable(self):
        shop, version = self.shop_snapshot()
        model, style = shop['models'][0], shop['styles'][0]
        model.setdefault('case_profiles', {})[style['id']] = dict(
            preview_mask_img='fixture://preview.png', print_line_img='fixture://print.png',
            print_w=70, print_h=140, print_x=2, print_y=3, print_angle=0)
        with mock.patch.object(app.commerce, 'sync_skus', side_effect=RuntimeError('fixture')):
            response = self.client.post('/api/admin/print/model-profiles', json=dict(
                model_id=model['id'], style_id=style['id'], shop_data=shop, expected_version=version))
        body = response.get_json()
        self.assertEqual((response.status_code, body['code']), (503, 'PROFILE_SYNC_FAILED'))
        self.assertIn('SKU同步失敗', body['msg'])
        self.assertTrue(body['version'])
        self.assertEqual(self.client.get('/api/shop_data').get_json()['version'], body['version'])

    def test_model_profile_sync_failure_is_clear_retryable_and_not_a_silent_success(self):
        shop, version = self.shop_snapshot()
        model = shop["models"][0]
        style_id = shop["styles"][0]["id"]
        model.setdefault("case_profiles", {})[style_id] = {
            "preview_mask_img": "fixture://preview.png", "print_line_img": "fixture://print.png",
            "print_w": 70, "print_h": 140, "print_x": 2, "print_y": 3, "print_angle": 0,
        }
        commerce_before = app.commerce.read()
        with mock.patch.object(app.print_center.store, "save_profiles", side_effect=RuntimeError("fixture")):
            response = self.client.post("/api/admin/print/model-profiles", json={
                "model_id": model["id"], "style_id": style_id,
                "shop_data": shop, "expected_version": version,
            })
        self.assertEqual((response.status_code, response.get_json()["code"]), (503, "PROFILE_SYNC_FAILED"))
        self.assertIn("再次按儲存", response.get_json()["msg"])
        self.assertTrue(response.get_json()["version"])
        self.assertEqual(app.commerce.read(), commerce_before)
        persisted = app.local_load_json(app.DATA_FILE, app.DEFAULT_SHOP_DATA)
        saved_model = next(row for row in persisted["models"] if row["id"] == model["id"])
        saved_profile = saved_model["case_profiles"][style_id]
        self.assertEqual((saved_profile["print_w"], saved_profile["print_h"]), (70, 140))
        self.assertEqual(self.client.post("/api/admin/print/profile", json={}).status_code, 404)

    def test_stale_model_save_does_not_write_catalog_or_profiles(self):
        stale_shop, stale_version = self.shop_snapshot()
        winner = copy.deepcopy(stale_shop)
        winner['brands'].append('另一個分頁已更新')
        winner_version = app.cloud_compare_and_swap_json(
            'shop_data', app.DATA_FILE, winner, stale_version)
        model = stale_shop['models'][0]
        style_id = stale_shop['styles'][0]['id']
        model.setdefault('case_profiles', {})[style_id] = {
            'preview_mask_img': 'fixture://preview.png', 'print_line_img': 'fixture://print.png',
            'print_w': 66, 'print_h': 133, 'print_x': 9, 'print_y': 8, 'print_angle': 7,
        }
        profiles_before = app.print_center.store.profiles()
        response = self.client.post('/api/admin/print/model-profiles', json={
            'model_id': model['id'], 'shop_data': stale_shop,
            'style_id': style_id, 'expected_version': stale_version,
        })
        self.assertEqual((response.status_code, response.get_json()['code']), (409, 'STALE_DATA'))
        current, current_version = self.shop_snapshot()
        self.assertEqual(current_version, winner_version)
        self.assertIn('另一個分頁已更新', current['brands'])
        current_model = next(row for row in current['models'] if row['id'] == model['id'])
        self.assertNotEqual(current_model.get('case_profiles', {}).get(style_id, {}).get('print_w'), 66)
        self.assertEqual(app.print_center.store.profiles(), profiles_before)

    def test_legacy_order_binding_is_explicit_print_only_and_required_before_prepare(self):
        self.order_id = self.create_order(style_id="style_color", color_name="粉")
        finance = self.make_legacy()
        self.sku_id = finance["sku_id"]
        commerce_before = app.commerce.read()
        dashboard = self.client.get("/api/admin/print/jobs").get_json()
        row = next(item for item in dashboard["rows"] if item["order_id"] == self.order_id)
        self.assertTrue(row["legacy_order"])
        self.assertTrue(row["binding_required"])
        self.assertEqual(row["sku_id"], "")
        self.assertEqual(row["suggested_sku_id"], self.sku_id)
        self.assertGreater(len(row["sku_candidates"]), 1)
        self.assertTrue(any(item["id"] == self.sku_id for item in row["sku_candidates"]))
        blocked = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual((blocked.status_code, blocked.get_json()["code"]), (409, "SKU_BINDING_REQUIRED"))

        wrong_sku = next(item["id"] for item in commerce_before["skus"] if item["style_id"] != finance["style_id"])
        rejected = self.client.post("/api/admin/print/binding", json={"order_id": self.order_id, "sku_id": wrong_sku})
        self.assertEqual((rejected.status_code, rejected.get_json()["code"]), (400, "INVALID_PRINT_SKU"))
        saved = self.client.post("/api/admin/print/binding", json={"order_id": self.order_id, "sku_id": self.sku_id})
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        self.assertEqual(app.print_center.store.binding(self.order_id)["source"], "ADMIN_CONFIRMED")
        self.assertEqual(app.commerce.read(), commerce_before)
        self.assertNotIn(self.order_id, app.commerce.read()["order_finance"])

        missing_profile = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual((missing_profile.status_code, missing_profile.get_json()["code"]),
                         (409, "PRODUCTION_STYLE_NOT_CONFIGURED"))
        self.save_profile()
        job = self.prepare()
        self.assertEqual(job["sku_id"], self.sku_id)
        self.assertTrue(job["profile_complete"])
        self.assertEqual(app.commerce.read(), commerce_before)

    def test_new_color_manual_prepare_materializes_profile_from_case_profile(self):
        self.save_profile()
        sku = self.add_color_sku("新色")
        self.assertIsNone(app.print_center.store.profile(sku["id"]))
        ready_client = app.print_center.client
        app.print_center.client = YunPrintClient(env={"CI": "true"})
        try:
            self.order_id = self.create_order(color_name="新色")
        finally:
            app.print_center.client = ready_client
        job = self.prepare()
        profile = app.print_center.store.profile(sku["id"])
        self.assertEqual(job["sku_id"], sku["id"])
        self.assertEqual(
            (profile["width_mm"], profile["height_mm"], profile["left_mm"],
             profile["top_mm"], profile["angle"], profile["copies"],
             profile["channel"], profile["spot_color"]),
            (80.0, 160.0, 1.5, 2.5, 0.0, 1, "1", ""),
        )

    def test_new_color_auto_enqueue_materializes_profile_before_early_check(self):
        self.save_profile()
        sku = self.add_color_sku("自動色")
        self.assertIsNone(app.print_center.store.profile(sku["id"]))
        self.order_id = self.create_order(color_name="自動色")
        app.print_center.recover_auto_handoffs_once()
        profile = app.print_center.store.profile(sku["id"])
        job = app.print_center.store.active_job(self.order_id)
        self.assertIsNotNone(profile)
        self.assertIsNotNone(job)
        self.assertEqual(job["sku_id"], sku["id"])
        self.assertEqual(
            (profile["width_mm"], profile["height_mm"], profile["left_mm"],
             profile["top_mm"], profile["angle"]),
            (80.0, 160.0, 1.5, 2.5, 0.0),
        )

    def test_materialization_does_not_replace_existing_calibrated_profile(self):
        self.save_profile()
        sku = self.add_color_sku("校正色")
        app.print_center.store.save_profile({
            "sku_id": sku["id"], "width_mm": 77, "height_mm": 155,
            "left_mm": 7, "top_mm": 8, "copies": 2, "spot_color": "",
            "channel": "1", "angle": 9,
        })
        ready_client = app.print_center.client
        app.print_center.client = YunPrintClient(env={"CI": "true"})
        try:
            self.order_id = self.create_order(color_name="校正色")
        finally:
            app.print_center.client = ready_client
        self.prepare()
        profile = app.print_center.store.profile(sku["id"])
        self.assertEqual(
            (profile["width_mm"], profile["height_mm"], profile["left_mm"],
             profile["top_mm"], profile["angle"], profile["copies"]),
            (77.0, 155.0, 7.0, 8.0, 9.0, 2),
        )

    def test_stale_sku_profile_cannot_bypass_missing_model_style_configuration(self):
        app.print_center.store.save_profile({
            "sku_id": self.sku_id, "width_mm": 80, "height_mm": 160,
            "left_mm": 0, "top_mm": 0, "copies": 1, "spot_color": "",
            "channel": "1", "angle": 0,
        })
        response = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (409, "PRODUCTION_STYLE_NOT_CONFIGURED"))
        self.assertEqual(app.print_center.store.list_jobs(), [])

    def test_legacy_root_profile_maps_only_to_crystal_style(self):
        model = {
            "preview_mask_img": "fixture://legacy-preview.png",
            "print_line_img": "fixture://legacy-print.png",
            "print_w": 70, "print_h": 140,
        }
        crystal = print_center._complete_model_style_profile(model, print_center.LEGACY_CRYSTAL_STYLE_ID)
        self.assertIs(crystal, model)
        self.assertIsNone(print_center._complete_model_style_profile(model, "style_mirror"))
        model["case_profiles"] = {print_center.LEGACY_CRYSTAL_STYLE_ID: {}}
        self.assertIsNone(print_center._complete_model_style_profile(model, print_center.LEGACY_CRYSTAL_STYLE_ID))

    def test_vendor_send_rechecks_model_style_configuration(self):
        self.save_profile()
        job = self.prepare()
        shop, _ = self.shop_snapshot()
        order = app.commerce.store.order(self.order_id)
        model = next(row for row in shop["models"] if row["id"] == order["model_id"])
        model.get("case_profiles", {}).pop(order["style_id"], None)
        app.local_save_json(app.DATA_FILE, shop)
        response = self.send(job["id"])
        self.assertEqual((response.status_code, response.get_json()["code"]),
                         (409, "PRODUCTION_STYLE_NOT_CONFIGURED"))
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))

    def test_legacy_binding_rejects_void_orders_and_finance_orders(self):
        finance_order = self.client.post("/api/admin/print/binding", json={"order_id": self.order_id, "sku_id": self.sku_id})
        self.assertEqual((finance_order.status_code, finance_order.get_json()["code"]), (409, "FINANCE_SKU_EXISTS"))
        self.make_legacy()
        self.assertEqual(self.client.post("/api/admin/order_action", json={
            "order_id": self.order_id, "action": "void", "idempotency_key": "void-legacy-bind-0001"
        }).status_code, 200)
        voided = self.client.post("/api/admin/print/binding", json={"order_id": self.order_id, "sku_id": self.sku_id})
        self.assertEqual((voided.status_code, voided.get_json()["code"]), (409, "VOID_ORDER"))

    def test_terminal_print_jobs_do_not_block_legacy_binding_or_change_history(self):
        for state in ("CANCELED", "FAILED", "COMPLETED"):
            with self.subTest(state=state):
                order_id, sku_id, job_before = self.create_legacy_job(state)
                commerce_before = app.commerce.read()
                response = self.client.post("/api/admin/print/binding", json={"order_id": order_id, "sku_id": sku_id})
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                self.assertEqual(app.print_center.store.binding(order_id)["sku_id"], sku_id)
                self.assertEqual(app.print_center.store.job(job_before["id"]), job_before)
                self.assertEqual(app.commerce.read(), commerce_before)

    def test_active_print_jobs_still_block_legacy_binding(self):
        for state in ("PREPARED", "QUEUED", "PRINTING", "UNKNOWN"):
            with self.subTest(state=state):
                order_id, sku_id, job_before = self.create_legacy_job(state)
                commerce_before = app.commerce.read()
                response = self.client.post("/api/admin/print/binding", json={"order_id": order_id, "sku_id": sku_id})
                self.assertEqual((response.status_code, response.get_json()["code"]), (409, "BINDING_LOCKED"))
                self.assertIsNone(app.print_center.store.binding(order_id))
                self.assertEqual(app.print_center.store.job(job_before["id"]), job_before)
                self.assertEqual(app.commerce.read(), commerce_before)

    def test_order_print_summaries_auth_validation_and_latest_attempt(self):
        self.save_profile()
        old = self.prepare()
        missing = self.client.get("/api/admin/print/order-summaries?order_ids=NO-SUCH-ORDER")
        self.assertEqual(missing.status_code, 200)
        self.assertIsNone(missing.get_json()["jobs"]["NO-SUCH-ORDER"]["job"])
        for bad in ("", "BAD!", ",".join(["ORDER-1"] * 201), "ORDER-1,"):
            response = self.client.get("/api/admin/print/order-summaries", query_string={"order_ids": bad})
            self.assertEqual(response.status_code, 400, bad)

        with self.client.session_transaction() as session:
            session.pop("logged_in", None)
        self.assertEqual(self.client.get("/api/admin/print/order-summaries?order_ids=" + self.order_id).status_code, 401)
        with self.client.session_transaction() as session:
            session["logged_in"] = True

        app.print_center.store.patch_job(old["id"], {"state": "FAILED"})
        retry = self.retry(old["id"], "summary-new-attempt-0001")
        self.assertEqual(retry.status_code, 200, retry.get_data(as_text=True))
        latest = retry.get_json()["job"]
        app.print_center.store.patch_job(old["id"], {"last_error": "late old update"})
        summary = self.client.get("/api/admin/print/order-summaries?order_ids=" + self.order_id)
        self.assertEqual(summary.status_code, 200)
        row = summary.get_json()["jobs"][self.order_id]
        self.assertEqual((row["job"]["id"], row["job"]["attempt_no"]),
                         (latest["id"], 2))
        self.assertFalse(row["physical_activity"])

        # Latest state may look failed, but older physical evidence wins.
        app.print_center.store.patch_job(old["id"], {
            "started_at": print_center.utcnow(), "vendor_raw_status": "1",
            "state": "FAILED",
        })
        app.print_center.store.patch_job(latest["id"], {"state": "FAILED"})
        updated = self.client.get("/api/admin/print/order-summaries?order_ids=" + self.order_id)
        self.assertTrue(updated.get_json()["jobs"][self.order_id]["physical_activity"])
        dashboard = self.client.get("/api/admin/print/jobs?order_id=" + self.order_id).get_json()
        self.assertTrue(dashboard["rows"][0]["prior_physical_activity"])
        self.assertEqual(dashboard["rows"][0]["job"]["id"], latest["id"])

    def test_new_order_cutoff_never_sends_old_prepared_jobs(self):
        self.save_profile()
        service = app.print_center
        old_id, new_id = self.create_order(), self.create_order()
        service.recover_auto_handoffs_once()
        old = service.store.latest_job(old_id)
        new = service.store.latest_job(new_id)
        self.assertIsNotNone(old)
        self.assertIsNotNone(new)
        cutoff = 2000000000
        native = mock.Mock()
        native.claim_print_handoffs_since.return_value = []
        original_order = service.app.commerce.store.order

        def order(order_id):
            row = original_order(order_id)
            if row:
                row["created_at_unix"] = cutoff if order_id == new_id else cutoff - 1
            return row

        with mock.patch.dict(os.environ, {"PRINT_AUTO_NEW_ORDERS_SINCE": str(cutoff)}), \
             mock.patch.object(app, "SUPABASE", native), \
             mock.patch.object(service.app.commerce.store, "order", side_effect=order), \
             mock.patch.object(service, "send") as send:
            self.assertTrue(service.auto_ready)
            service.dispatch_auto_once()
            send.assert_called_once_with(new["id"], service._auto_key("send", new["id"]))
            native.claim_print_handoffs_since.assert_called_once_with(cutoff, 1, 600)
        with mock.patch.dict(os.environ, {"PRINT_AUTO_NEW_ORDERS_SINCE": "invalid"}):
            self.assertFalse(service.auto_ready)
            self.assertTrue(service.vendor_ready)  # manual upload unaffected
            self.assertEqual(service.dispatch_auto_once(), [])

    def test_auto_prepared_paging_skips_many_manual_jobs(self):
        self.save_profile()
        auto_order_id = self.create_order()
        app.print_center.recover_auto_handoffs_once()
        auto_job = app.print_center.store.latest_job(auto_order_id)
        fields = list(auto_job)
        marks = ",".join("?" for _ in fields)
        with app.print_center.store.connection(True) as db:
            for index in range(125):
                row = {**auto_job, "id": str(uuid.uuid4()),
                       "order_id": f"MANUAL-PREPARED-{index}",
                       "created_at": "2020-01-01T00:00:00+00:00",
                       "updated_at": "2020-01-01T00:00:00+00:00",
                       "prepared_at": "2020-01-01T00:00:00+00:00"}
                db.execute(f"INSERT INTO print_jobs ({','.join(fields)}) VALUES ({marks})",
                           [int(value) if key == "profile_complete" else value
                            for key, value in row.items()])
        # Without pagination, only the first 100 manual rows would be scanned.
        candidates = app.print_center.store.auto_prepared_jobs(limit=1)
        self.assertEqual([row["id"] for row in candidates], [auto_job["id"]])

    def test_stale_auto_recovery_is_disabled_without_operator_opt_in(self):
        self.save_profile()
        order_id = self.create_order()
        app.print_center.recover_auto_handoffs_once()
        job = app.print_center.store.latest_job(order_id)
        with mock.patch.object(app.print_center.store, "claim_send_if_safe",
                               side_effect=RuntimeError("missing preclaim RPC")):
            app.print_center.dispatch_auto_once()
        old_key = app.print_center._auto_key("send", job["id"])
        with app.print_center.store.connection(True) as db:
            db.execute("UPDATE print_requests SET updated_at='2020-01-01T00:00:00+00:00' "
                       "WHERE request_key=?", (old_key,))
        with mock.patch.dict(os.environ, {"PRINT_AUTO_RECOVER_STALE_SENDS": "false"}):
            self.assertFalse(any(x["id"] == job["id"] for x in app.print_center.store.auto_prepared_jobs()))
            before_calls = len(self.fake.calls)
            app.print_center.dispatch_auto_once()
            self.assertEqual(len(self.fake.calls), before_calls)
            self.assertEqual(app.print_center.store.job(job["id"])["state"], "PREPARED")
            self.assertIsNone(app.print_center.store.request(
                app.print_center._auto_key("send-recovery", job["id"])))
        with mock.patch.dict(os.environ, {"PRINT_AUTO_RECOVER_STALE_SENDS": "1"}):
            candidates = [x for x in app.print_center.store.auto_prepared_jobs() if x["id"] == job["id"]]
            self.assertEqual(len(candidates), 1)
            self.assertTrue(candidates[0]["_auto_recovery"])

    def test_preclaim_auto_send_crash_recovers_original_attempt_once(self):
        self.enterContext(mock.patch.dict(os.environ, {"PRINT_AUTO_RECOVER_STALE_SENDS": "1"}))
        self.save_profile()
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "recovered-stale-auto", "status": 0}}
        order_id = self.create_order()
        app.print_center.recover_auto_handoffs_once()
        job = app.print_center.store.latest_job(order_id)
        with mock.patch.object(app.print_center.store, "claim_send_if_safe",
                               side_effect=RuntimeError("missing preclaim RPC")):
            app.print_center.dispatch_auto_once()
        self.assertEqual(app.print_center.store.job(job["id"])["state"], "PREPARED")
        self.assertFalse(any(path == "/api/Device/receiveTask" for path, _ in self.fake.calls))
        key = app.print_center._auto_key("send", job["id"])
        self.assertEqual(app.print_center.store.request(key)["status"], "IN_PROGRESS")
        self.assertEqual(app.print_center.store.auto_prepared_jobs(), [])

        # Stale means no in-flight handler remains; do not depend on real clock.
        with app.print_center.store.connection(True) as db:
            db.execute("UPDATE print_requests SET updated_at='2020-01-01T00:00:00+00:00' "
                       "WHERE request_key=?", (key,))
        candidates = [x for x in app.print_center.store.auto_prepared_jobs()
                      if x["id"] == job["id"]]
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0]["_auto_recovery"])
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        latest = app.print_center.store.latest_job(order_id)
        self.assertEqual((latest["id"], latest["state"], latest["vendor_taskid"]),
                         (job["id"], "QUEUED", "recovered-stale-auto"))
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path == "/api/Device/receiveTask"]), 1)
        self.assertEqual(app.print_center.store.request(
            app.print_center._auto_key("send-recovery", job["id"]))["status"], "COMPLETED")

    def test_auto_recovery_never_retries_claimed_or_ambiguous_vendor_work(self):
        self.enterContext(mock.patch.dict(os.environ, {"PRINT_AUTO_RECOVER_STALE_SENDS": "1"}))
        self.save_profile()
        order_id = self.create_order()
        app.print_center.recover_auto_handoffs_once()
        job = app.print_center.store.latest_job(order_id)
        with mock.patch.object(app.print_center.store, "claim_send_if_safe",
                               side_effect=RuntimeError("missing preclaim RPC")):
            app.print_center.dispatch_auto_once()
        key = app.print_center._auto_key("send", job["id"])
        with app.print_center.store.connection(True) as db:
            db.execute("UPDATE print_requests SET updated_at='2020-01-01T00:00:00+00:00' "
                       "WHERE request_key=?", (key,))
        self.assertEqual(len(app.print_center.store.auto_prepared_jobs()), 1)

        # Any claim token means the vendor *might* have been reached.
        app.print_center.store.patch_job(job["id"], {
            "artwork_token_expires_at": "2035-01-01T00:00:00+00:00",
        })
        self.assertEqual(app.print_center.store.auto_prepared_jobs(), [])
        app.print_center.store.patch_job(job["id"], {
            "artwork_token_expires_at": None,
            "ambiguous_operation": "receiveTask",
        })
        self.assertEqual(app.print_center.store.auto_prepared_jobs(), [])
        app.print_center.store.patch_job(job["id"], {
            "ambiguous_operation": None,
            "vendor_raw_status": "0",
        })
        self.assertEqual(app.print_center.store.auto_prepared_jobs(), [])
        app.print_center.store.patch_job(job["id"], {"vendor_raw_status": None})
        self.assertEqual(len(app.print_center.store.auto_prepared_jobs()), 1)

        # Even if a recovery request itself crashes pre-claim, never loop.
        recovery_key = app.print_center._auto_key("send-recovery", job["id"])
        app.print_center.store.claim_request(
            recovery_key, "send", job["id"], print_center._payload_hash("send", job["id"]))
        self.assertEqual(app.print_center.store.auto_prepared_jobs(), [])

    def test_new_order_is_durably_prepared_then_received_once_in_background(self):
        self.save_profile()
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "auto-task-one", "status": 0}}
        order_id = self.create_order()
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        app.print_center.recover_auto_handoffs_once()
        job = app.print_center.store.latest_job(order_id)
        self.assertEqual(job["state"], "PREPARED")
        self.assertEqual([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"], [])
        self.assertEqual(len(app.print_center.store.auto_prepared_jobs()), 1)

        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        stored = app.print_center.store.latest_job(order_id)
        self.assertEqual((stored["state"], stored["vendor_taskid"]), ("QUEUED", "auto-task-one"))
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"]), 1)
        self.assertFalse(any(path in ("/api/Device/startPrint", "/api/Device/pushPrint") for path, _ in self.fake.calls))

    def test_checkout_retry_and_redeploy_drain_do_not_duplicate_vendor_task(self):
        self.save_profile()
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "auto-task-replay", "status": 0}}
        key = "checkout-auto-replay-0001"
        payload = {
            "idempotency_key": key, "print_file": PNG, "mockup_file": PNG,
            "model_id": app.DEFAULT_SHOP_DATA["models"][0]["id"],
            "style_id": app.DEFAULT_SHOP_DATA["styles"][0]["id"], "color_name": "透明",
            "quantity": 1, "customer_name": "重送測試", "payment_method": "現金", "design_json": {},
        }
        first_response = self.client.post("/api/create_order", json=payload)
        second_response = self.client.post("/api/create_order", json=payload)
        self.assertEqual((first_response.status_code, second_response.status_code), (200, 200))
        order_id = first_response.get_json()["order_id"]
        self.assertEqual(second_response.get_json()["order_id"], order_id)
        app.print_center.recover_auto_handoffs_once()
        first = app.print_center.store.latest_job(order_id)
        second = app.print_center.enqueue_auto(order_id)["job"]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(app.print_center.store.list_jobs()), 1)

        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"]), 1)

    def test_historical_checkout_replay_without_marker_never_auto_prepares(self):
        key = "historical-checkout-0001"
        order_id = self.create_order(key=key)
        self.remove_auto_marker(key)
        self.save_profile()

        with mock.patch.object(app.print_center, "enqueue_auto") as enqueue:
            replayed_order_id = self.create_order(key=key)
        self.assertEqual(replayed_order_id, order_id)
        enqueue.assert_not_called()
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        self.assertEqual([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"], [])

    def test_committed_marker_recovers_after_post_commit_enqueue_crash(self):
        self.save_profile()
        key = "recover-auto-checkout-001"
        order_id = self.create_order(key=key)
        with mock.patch.object(app.print_center, "enqueue_auto", side_effect=TimeoutError("fixture outage")):
            app.print_center.recover_auto_handoffs_once()
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        self.assertTrue(app.commerce.read()["requests"][key]["auto_print_v1"])
        with app.print_center.store.connection(True) as db:
            row = db.execute("SELECT state FROM print_handoffs WHERE order_id=?", (order_id,)).fetchone()
            self.assertEqual(row[0], "RETRY")
            db.execute("UPDATE print_handoffs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE order_id=?", (order_id,))

        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "recovered-auto-task", "status": 0}}
        # Simulate restart recovery without replaying checkout.
        app.print_center.recover_auto_handoffs_once()
        self.assertEqual(app.print_center.store.latest_job(order_id)["state"], "PREPARED")
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        job = app.print_center.store.latest_job(order_id)
        self.assertEqual((job["state"], job["vendor_taskid"]), ("QUEUED", "recovered-auto-task"))
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"]), 1)

    def test_renderer_error_preserves_stage_and_retry_policy_at_service_boundary(self):
        from editable_stickers import ProductionRenderError
        self.save_profile()
        before = copy.deepcopy(app.commerce.read())
        cases = [('PRODUCTION_RENDERER_TIMEOUT', 'worker', True),
                 ('PRODUCTION_STORAGE_READ_FAILED', 'sources', True),
                 ('PRODUCTION_FONT_MISMATCH', 'fonts', False),
                 ('PRODUCTION_GEOMETRY_MISMATCH', 'geometry', False)]
        for code, stage, retryable in cases:
            with self.subTest(code=code), mock.patch('editable_stickers.configured', return_value=True), \
                    mock.patch('editable_stickers.render', side_effect=ProductionRenderError(
                        code, stage, 'isolated failure', retryable=retryable)):
                with self.assertRaises(print_center.PrintError) as caught:
                    app.print_center._create_prepared_attempt(self.order_id)
                error = caught.exception
                self.assertEqual((error.code, error.stage, error.retryable, error.status),
                                 (code, stage, retryable, 503 if retryable else 422))
        self.assertIsNone(app.print_center.store.latest_job(self.order_id))
        self.assertEqual(app.commerce.read(), before)
        self.assertEqual(self.fake.calls, [])

    def test_renderer_transient_failures_retry_at_most_eight_times_without_vendor(self):
        from editable_stickers import ProductionRenderError
        self.save_profile()
        for index, (code, stage) in enumerate((('PRODUCTION_RENDERER_TIMEOUT', 'worker'),
                                              ('PRODUCTION_STORAGE_READ_FAILED', 'sources'))):
            order_id = self.create_order(key=f'renderer-retry-limit-{index:04d}')
            before = copy.deepcopy(app.commerce.read())
            with mock.patch('editable_stickers.configured', return_value=True), \
                    mock.patch('editable_stickers.render', side_effect=ProductionRenderError(
                        code, stage, 'isolated transient error', retryable=True)) as render:
                for attempt in range(1, 9):
                    with self.subTest(code=code, attempt=attempt):
                        app.print_center.recover_auto_handoffs_once(limit=1)
                        with app.print_center.store.connection(True) as db:
                            row = db.execute('SELECT state,attempt_count,last_error_code FROM print_handoffs WHERE order_id=?',
                                             (order_id,)).fetchone()
                            self.assertEqual(tuple(row), ('FAILED' if attempt == 8 else 'RETRY', attempt, code))
                            db.execute("UPDATE print_handoffs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE order_id=?", (order_id,))
                app.print_center.recover_auto_handoffs_once()
                self.assertEqual(render.call_count, 8)
            self.assertIsNone(app.print_center.store.latest_job(order_id))
            self.assertEqual(app.commerce.read(), before)
        self.assertEqual(self.fake.calls, [])

    def test_renderer_permanent_contract_failures_remain_in_review(self):
        from editable_stickers import ProductionRenderError
        self.save_profile()
        for index, (code, stage) in enumerate((('PRODUCTION_FONT_MISMATCH', 'fonts'),
                                              ('PRODUCTION_GEOMETRY_MISMATCH', 'geometry'))):
            order_id = self.create_order(key=f'renderer-review-{index:04d}')
            before = copy.deepcopy(app.commerce.read())
            with mock.patch('editable_stickers.configured', return_value=True), \
                    mock.patch('editable_stickers.render', side_effect=ProductionRenderError(
                        code, stage, 'isolated invalid contract')) as render:
                app.print_center.recover_auto_handoffs_once()
                app.print_center.recover_auto_handoffs_once()
                self.assertEqual(render.call_count, 1)
            with app.print_center.store.connection() as db:
                row = db.execute('SELECT state,attempt_count,last_error_code FROM print_handoffs WHERE order_id=?',
                                 (order_id,)).fetchone()
            self.assertEqual(tuple(row), ('REVIEW', 1, code))
            self.assertIsNone(app.print_center.store.latest_job(order_id))
            self.assertEqual(app.commerce.read(), before)
        self.assertEqual(self.fake.calls, [])

    def test_renderer_retry_recovers_and_receives_task_exactly_once(self):
        from editable_stickers import ProductionRenderError
        self.save_profile()
        order_id = self.create_order(key='renderer-recovery-exactly-once')
        before = copy.deepcopy(app.commerce.read())
        for code, stage in (('PRODUCTION_RENDERER_TIMEOUT', 'worker'),
                            ('PRODUCTION_STORAGE_READ_FAILED', 'sources')):
            with mock.patch('editable_stickers.configured', return_value=True), \
                    mock.patch('editable_stickers.render', side_effect=ProductionRenderError(
                        code, stage, 'isolated recovery test', retryable=True)):
                app.print_center.dispatch_auto_once()
            self.assertIsNone(app.print_center.store.latest_job(order_id))
            self.assertEqual(self.fake.calls, [])
            with app.print_center.store.connection(True) as db:
                db.execute("UPDATE print_handoffs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE order_id=?", (order_id,))
        self.fake.responses['/api/Device/receiveTask'] = {
            'code': 0, 'data': {'taskid': 'renderer-recovered-task', 'status': 0}}
        for _ in range(3):
            app.print_center.dispatch_auto_once()
        jobs = [row for row in app.print_center.store.list_jobs() if row['order_id'] == order_id]
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]['state'], jobs[0]['vendor_taskid']), ('QUEUED', 'renderer-recovered-task'))
        self.assertEqual(len([path for path, _ in self.fake.calls if path == '/api/Device/receiveTask']), 1)
        self.assertEqual(app.commerce.read(), before)

    def test_handoff_claims_just_in_time_and_reads_new_checkout_receipt(self):
        self.save_profile()
        first = self.create_order(key='handoff-just-in-time-first')
        created = []
        original = app.print_center.enqueue_auto
        def enqueue(order_id):
            if order_id == first:
                created.append(self.create_order(key='handoff-committed-during-render'))
            return original(order_id)
        with mock.patch.object(app.print_center, 'enqueue_auto', side_effect=enqueue), \
                mock.patch.object(app.print_center.store, 'claim_handoffs', wraps=app.print_center.store.claim_handoffs) as claim:
            recovered = app.print_center.recover_auto_handoffs_once(limit=20)
        self.assertEqual(len(recovered), 2)
        for call in claim.call_args_list:
            self.assertEqual(call.kwargs, {'limit': 1, 'lease_seconds': 600})
        for order_id in [first, *created]:
            self.assertEqual(app.print_center.store.latest_job(order_id)['state'], 'PREPARED')
        self.assertEqual(self.fake.calls, [])

    def test_committed_checkout_survives_auto_eligibility_read_failure(self):
        self.save_profile()
        key = 'post-commit-eligibility-outage-0001'
        before = app.commerce.read()
        with mock.patch.object(app.print_center, 'wake_dispatcher',
                               side_effect=TimeoutError('post-commit wake failure')):
            order_id = self.create_order(key=key)
        committed = app.commerce.read()
        self.assertEqual(len(committed['order_finance']), len(before['order_finance']) + 1)
        sku = next(s for s in committed['skus'] if s['id'] == self.sku_id)
        self.assertEqual(sku['stock_qty'], next(s for s in before['skus'] if s['id'] == self.sku_id)['stock_qty'] - 1)
        self.assertEqual(app.commerce.read(), committed)
        self.assertEqual(self.fake.calls, [])
        self.fake.responses['/api/Device/receiveTask'] = {
            'code': 0, 'data': {'taskid': 'eligibility-recovery-task', 'status': 0}}
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        self.assertEqual(app.print_center.store.latest_job(order_id)['state'], 'QUEUED')
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path == '/api/Device/receiveTask']), 1)

    def test_outbox_multi_worker_recovery_is_unique_and_does_not_repeat_commerce(self):
        self.save_profile()
        key = "outbox-workers-00000001"
        order_id = self.create_order(key=key)
        committed = copy.deepcopy(app.commerce.read())
        finance = copy.deepcopy(committed["order_finance"][order_id])
        stock = next(row for row in committed["skus"] if row["id"] == self.sku_id)["stock_qty"]

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(lambda _index: app.print_center.recover_auto_handoffs_once(),
                          range(20)))
        jobs = [row for row in app.print_center.store.list_jobs()
                if row["order_id"] == order_id]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["state"], "PREPARED")
        after = app.commerce.read()
        self.assertEqual(after["order_finance"][order_id], finance)
        self.assertEqual(next(row for row in after["skus"]
                              if row["id"] == self.sku_id)["stock_qty"], stock)
        self.assertEqual(after["requests"][key], committed["requests"][key])

        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "outbox-worker-task", "status": 0}}
        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(lambda _index: app.print_center.dispatch_auto_once(),
                          range(20)))
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path == "/api/Device/receiveTask"]), 1)
        self.assertFalse(any(path in ("/api/Device/startPrint", "/api/Device/pushPrint")
                             for path, _ in self.fake.calls))

    def test_outbox_supabase_style_read_outage_retries_without_client_replay(self):
        self.save_profile()
        order_id = self.create_order(key="outbox-read-outage-0001")
        with mock.patch.object(app.commerce, "read", side_effect=TimeoutError("db unavailable")):
            with self.assertRaises(TimeoutError):
                app.print_center.recover_auto_handoffs_once()
        with app.print_center.store.connection(True) as db:
            row = db.execute("SELECT state,last_error_code FROM print_handoffs WHERE order_id=?",
                             (order_id,)).fetchone()
            self.assertEqual(tuple(row), ("RETRY", "COMMERCE_UNAVAILABLE"))
            db.execute("UPDATE print_handoffs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE order_id=?",
                       (order_id,))
        app.print_center.recover_auto_handoffs_once()
        self.assertEqual(app.print_center.store.latest_job(order_id)["state"], "PREPARED")

    def test_outbox_item_failure_isolated_and_storage_recovery_is_bounded(self):
        self.save_profile()
        first = self.create_order(key="outbox-storage-first-0001")
        second = self.create_order(key="outbox-storage-second-001")
        original = app.print_center.enqueue_auto
        calls = {"count": 0}

        def flaky(order_id):
            calls["count"] += 1
            if calls["count"] == 1:
                raise TimeoutError("private storage temporarily unavailable")
            return original(order_id)

        with mock.patch.object(app.print_center, "enqueue_auto", side_effect=flaky):
            recovered = app.print_center.recover_auto_handoffs_once(limit=20)
        self.assertEqual(len(recovered), 1)
        with app.print_center.store.connection() as db:
            states = {row["order_id"]: row["state"] for row in db.execute(
                "SELECT order_id,state FROM print_handoffs WHERE order_id IN (?,?)", (first, second))}
        self.assertEqual(sorted(states.values()), ["PREPARED", "RETRY"])
        failed_order = next(order for order, state in states.items() if state == "RETRY")
        with app.print_center.store.connection(True) as db:
            db.execute("UPDATE print_handoffs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE order_id=?",
                       (failed_order,))
        app.print_center.recover_auto_handoffs_once()
        self.assertEqual(app.print_center.store.latest_job(failed_order)["state"], "PREPARED")

    def test_outbox_state_write_failure_isolated_and_lease_recovers(self):
        self.save_profile()
        first = self.create_order(key="outbox-finish-first-00001")
        second = self.create_order(key="outbox-finish-second-0001")
        original = app.print_center.store.finish_handoff
        failed_once = {"value": False}

        def flaky(handoff_id, lease_token, state, **fields):
            if state == "PREPARED" and not failed_once["value"]:
                failed_once["value"] = True
                raise TimeoutError("finish RPC response lost")
            return original(handoff_id, lease_token, state, **fields)

        with mock.patch.object(app.print_center.store, "finish_handoff", side_effect=flaky):
            app.print_center.recover_auto_handoffs_once(limit=20)
        self.assertIsNotNone(app.print_center.store.latest_job(first))
        self.assertIsNotNone(app.print_center.store.latest_job(second))
        with app.print_center.store.connection(True) as db:
            rows = {row["order_id"]: row["state"] for row in db.execute(
                "SELECT order_id,state FROM print_handoffs WHERE order_id IN (?,?)", (first, second))}
            self.assertEqual(sorted(rows.values()), ["CLAIMED", "PREPARED"])
            db.execute("""UPDATE print_handoffs SET lease_expires_at='2000-01-01T00:00:00+00:00'
                WHERE state='CLAIMED' AND order_id IN (?,?)""", (first, second))
        app.print_center.recover_auto_handoffs_once()
        with app.print_center.store.connection() as db:
            final = {row["order_id"]: row["state"] for row in db.execute(
                "SELECT order_id,state FROM print_handoffs WHERE order_id IN (?,?)", (first, second))}
        self.assertEqual(set(final.values()), {"PREPARED"})
        self.assertEqual(len([row for row in app.print_center.store.list_jobs()
                              if row["order_id"] in (first, second)]), 2)

    def test_disabled_vendor_keeps_new_order_pending_until_reenabled(self):
        self.save_profile()
        enabled_client = app.print_center.client
        app.print_center.client = YunPrintClient(env={"CI": "true"})
        before = app.commerce.read()
        before_stock = next(row for row in before["skus"]
                            if row["id"] == self.sku_id)["stock_qty"]
        order_id = self.create_order(key="vendor-pause-resume-0001")
        committed = copy.deepcopy(app.commerce.read())
        for _ in range(12):
            self.assertEqual(app.print_center.dispatch_auto_once(), [])
            self.assertEqual(app.print_center.recover_auto_handoffs_once(), [])
        with app.print_center.store.connection() as db:
            row = db.execute("""SELECT state,attempt_count,prepared_job_id
                FROM print_handoffs WHERE order_id=?""", (order_id,)).fetchone()
        self.assertEqual(tuple(row), ("PENDING", 0, None))
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        self.assertEqual(next(row for row in committed["skus"]
                              if row["id"] == self.sku_id)["stock_qty"], before_stock - 1)

        app.print_center.client = enabled_client
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "vendor-resumed-once", "status": 0}}
        for _ in range(4):
            app.print_center.dispatch_auto_once()
        jobs = [row for row in app.print_center.store.list_jobs()
                if row["order_id"] == order_id]
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["state"], jobs[0]["vendor_taskid"]),
                         ("QUEUED", "vendor-resumed-once"))
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path == "/api/Device/receiveTask"]), 1)
        after = app.commerce.read()
        self.assertEqual(after["order_finance"][order_id], committed["order_finance"][order_id])
        self.assertEqual(next(row for row in after["skus"]
                              if row["id"] == self.sku_id)["stock_qty"], before_stock - 1)

    def test_finish_handoff_requires_real_same_order_job(self):
        self.save_profile()
        first = self.create_order(key="finish-handoff-first-0001")
        second = self.create_order(key="finish-handoff-second-001")
        claimed = {row["order_id"]: row for row in
                   app.print_center.store.claim_handoffs(limit=20, lease_seconds=90)}
        first_claim = claimed[first]
        first_job = app.print_center.prepare(
            first, "finish-handoff-first-job-0001")
        second_job = app.print_center.prepare(
            second, "finish-handoff-second-job-001")

        missing = app.print_center.store.finish_handoff(
            first_claim["id"], first_claim["lease_token"], "PREPARED")
        self.assertEqual(missing["code"], "PREPARED_JOB_REQUIRED")
        wrong = app.print_center.store.finish_handoff(
            first_claim["id"], first_claim["lease_token"], "PREPARED",
            prepared_job_id=second_job["id"])
        self.assertEqual(wrong["code"], "PREPARED_JOB_MISMATCH")
        with app.print_center.store.connection() as db:
            unchanged = db.execute("""SELECT state,prepared_job_id,lease_token
                FROM print_handoffs WHERE id=?""", (first_claim["id"],)).fetchone()
        self.assertEqual((unchanged["state"], unchanged["prepared_job_id"],
                          unchanged["lease_token"]),
                         ("CLAIMED", None, first_claim["lease_token"]))
        accepted = app.print_center.store.finish_handoff(
            first_claim["id"], first_claim["lease_token"], "PREPARED",
            prepared_job_id=first_job["id"])
        self.assertTrue(accepted["ok"])

    def test_expired_lease_two_workers_still_create_and_send_once(self):
        self.save_profile()
        key = "lease-expiry-workers-0001"
        before = app.commerce.read()
        before_stock = next(row for row in before["skus"]
                            if row["id"] == self.sku_id)["stock_qty"]
        order_id = self.create_order(key=key)
        committed = copy.deepcopy(app.commerce.read())
        original = app.print_center.enqueue_auto
        first_started = threading.Event()
        release_first = threading.Event()
        counter_lock = threading.Lock()
        calls = {"value": 0}

        def slow_first(current_order_id):
            with counter_lock:
                calls["value"] += 1
                number = calls["value"]
            if number == 1:
                first_started.set()
                self.assertTrue(release_first.wait(10))
            return original(current_order_id)

        with mock.patch.object(app.print_center, "enqueue_auto", side_effect=slow_first):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first_worker = pool.submit(app.print_center.recover_auto_handoffs_once)
                self.assertTrue(first_started.wait(10))
                with app.print_center.store.connection(True) as db:
                    db.execute("""UPDATE print_handoffs
                        SET lease_expires_at='2000-01-01T00:00:00+00:00'
                        WHERE order_id=? AND state='CLAIMED'""", (order_id,))
                second_worker = pool.submit(app.print_center.recover_auto_handoffs_once)
                second_worker.result(timeout=10)
                release_first.set()
                first_worker.result(timeout=10)

        jobs = [row for row in app.print_center.store.list_jobs()
                if row["order_id"] == order_id]
        self.assertEqual(len(jobs), 1)
        with app.print_center.store.connection() as db:
            handoff = db.execute("""SELECT state,prepared_job_id
                FROM print_handoffs WHERE order_id=?""", (order_id,)).fetchone()
        self.assertEqual((handoff["state"], handoff["prepared_job_id"]),
                         ("PREPARED", jobs[0]["id"]))
        self.fake.responses["/api/Device/receiveTask"] = {
            "code": 0, "data": {"taskid": "lease-recovered-once", "status": 0}}
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _index: app.print_center.dispatch_auto_once(), range(8)))
        self.assertEqual(len([path for path, _ in self.fake.calls
                              if path == "/api/Device/receiveTask"]), 1)
        after = app.commerce.read()
        self.assertEqual(after["order_finance"][order_id], committed["order_finance"][order_id])
        self.assertEqual(next(row for row in after["skus"]
                              if row["id"] == self.sku_id)["stock_qty"], before_stock - 1)

    def test_historical_review_blocks_every_manual_path_beyond_alert_page(self):
        self.save_profile()
        job = self.prepare()
        with app.print_center.store.connection(True) as db:
            for i in range(25):
                db.execute("""INSERT INTO print_handoffs
                    (id,order_id,request_key,marker_version,state,created_at,updated_at)
                    VALUES (?,?,?,'legacy-auto-print-v1','REVIEW',?,?)""",
                    (str(uuid.uuid4()), self.order_id if i == 0 else f"REVIEW-{i}",
                     f"review-request-{i}", f"2026-01-{i+1:02d}", f"2026-01-{i+1:02d}"))
        before = copy.deepcopy(app.commerce.read())
        for state in ("PREPARED", "FAILED", "UNKNOWN"):
            app.print_center.store.patch_job(job["id"], {"state": state})
            for action, payload in (("prepare", {"order_id": self.order_id}),
                                    ("send", {"job_id": job["id"]})):
                response = self.post(action, payload)
                self.assertEqual(response.get_json()["code"], "HANDOFF_REVIEW_REQUIRED")
        app.print_center.store.patch_job(job["id"], {"state": "FAILED"})
        self.assertEqual(self.post("retry", {"job_id": job["id"]}).get_json()["code"], "HANDOFF_REVIEW_REQUIRED")
        exact = self.client.get("/api/admin/print/jobs?order_id=" + self.order_id).get_json()
        self.assertEqual(exact["rows"][0]["handoff_alert"]["state"], "REVIEW")
        self.assertNotIn(self.order_id, [a["order_id"] for a in exact["handoffs"]["alerts"]])
        self.assertTrue(exact["handoffs"]["truncated"])
        page2 = self.client.get("/api/admin/print/handoffs?offset=20").get_json()
        self.assertIn(self.order_id, [a["order_id"] for a in page2["handoffs"]["alerts"]])
        self.assertEqual(app.commerce.read(), before)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(len(app.print_center.store.jobs_for_order(self.order_id)), 1)

    def test_legacy_cutoff_candidate_is_alert_only_and_never_auto_sent(self):
        self.save_profile()
        key = "legacy-cutoff-review-0001"
        order_id = self.create_order(key=key)
        self.remove_auto_marker(key)
        for _ in range(3):
            app.print_center.dispatch_auto_once()
        self.assertIsNone(app.print_center.store.latest_job(order_id))
        self.assertEqual(self.fake.calls, [])
        payload = self.client.get("/api/admin/print/jobs").get_json()
        alert = next(row for row in payload["handoffs"]["alerts"]
                     if row["state"] == "REVIEW")
        self.assertEqual(alert["order_id"], order_id)
        self.assertEqual(len(alert["order_ref"]), 12)
        self.assertNotIn(order_id, json.dumps(app.print_center.store.handoff_summary()))
        exact = self.client.get("/api/admin/print/jobs?order_id=" + order_id).get_json()
        self.assertEqual(exact["rows"][0]["handoff_alert"]["state"], "REVIEW")
        with self.client.session_transaction() as session:
            session.pop("logged_in", None)
        self.assertEqual(self.client.get("/api/admin/print/jobs").status_code, 401)
        with self.client.session_transaction() as session:
            session["logged_in"] = True

    def test_historical_replay_never_retries_terminal_failed_or_completed_job(self):
        self.save_profile()
        for index, state in enumerate(("FAILED", "COMPLETED"), start=1):
            with self.subTest(state=state):
                key = f"historical-terminal-{index:04d}"
                with mock.patch.object(app.print_center, "enqueue_auto"):
                    order_id = self.create_order(key=key)
                self.order_id = order_id
                job = self.prepare(f"manual-historical-{index:04d}")
                self.remove_auto_marker(key)
                app.print_center.store.patch_job(job["id"], {"state": state})
                count_before = len(app.print_center.store.list_jobs())

                with mock.patch.object(app.print_center, "enqueue_auto") as enqueue:
                    self.assertEqual(self.create_order(key=key), order_id)
                enqueue.assert_not_called()
                latest = app.print_center.store.latest_job(order_id)
                self.assertEqual((latest["id"], latest["state"]), (job["id"], state))
                self.assertEqual(len(app.print_center.store.list_jobs()), count_before)
        self.assertEqual([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"], [])

    def test_auto_handoff_skips_missing_profile_disabled_vendor_and_history(self):
        self.assertIsNone(app.print_center.store.latest_job(self.order_id))
        self.save_profile()
        manual = self.prepare()
        app.print_center.dispatch_auto_once()
        self.assertEqual(app.print_center.store.job(manual["id"])["state"], "PREPARED")
        self.assertEqual([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"], [])

        app.print_center.client = YunPrintClient(env={"CI": "true"})
        disabled_order = self.create_order()
        self.assertIsNone(app.print_center.store.latest_job(disabled_order))

    def test_auto_timeout_keeps_checkout_and_locks_unknown_without_resend(self):
        self.save_profile()
        self.fake.timeout_paths.add("/api/Device/receiveTask")
        order_id = self.create_order()
        self.assertIsNotNone(app.commerce.store.order(order_id))
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        job = app.print_center.store.latest_job(order_id)
        self.assertEqual((job["state"], job["ambiguous_operation"]), ("UNKNOWN", "receiveTask"))
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"]), 1)

    def test_auto_vendor_rejection_leaves_manual_send_fallback_with_reason(self):
        self.save_profile()
        self.fake.responses["/api/Device/receiveTask"] = {"code": 9, "msg": "fixture reject"}
        order_id = self.create_order()
        app.print_center.dispatch_auto_once()
        app.print_center.dispatch_auto_once()
        job = app.print_center.store.latest_job(order_id)
        self.assertEqual(job["state"], "PREPARED")
        self.assertIn("拒絕", job["last_error"])
        self.assertEqual(len([path for path, _ in self.fake.calls if path == "/api/Device/receiveTask"]), 1)
        rows = self.client.get("/api/admin/print/jobs").get_json()["rows"]
        row = next(row for row in rows if row["order_id"] == order_id)
        self.assertEqual(row["job"]["state"], "PREPARED")
        self.assertTrue(row["job"]["last_error"])

    def test_print_center_ui_has_a5_guidance_and_no_start_action(self):
        source = (Path(__file__).parent / "static" / "admin-print-center.js").read_text(encoding="utf-8")
        admin = (Path(__file__).parent / "admin.html").read_text(encoding="utf-8")
        self.assertNotIn('data-pc="start"', source)
        self.assertNotIn('data-pc="profile"', source)
        self.assertIn('data-pc="retry"', source)
        self.assertIn("['FAILED','CANCELED']", source)
        self.assertIn('列印嘗試：#', source)
        self.assertIn("prior_attempt_activity", source)
        self.assertIn("舊列印嘗試回報可能已列印", source)
        self.assertIn('data-pc="handoff-order"', source)
        self.assertIn("!reviewHold", source)
        self.assertNotIn("id='pc-modal'", source)
        self.assertNotIn('id="pc-modal"', source)
        self.assertIn("請到「品牌及型號」設定列印參數", source)
        self.assertIn('id="model-profile-admin"', admin)
        profile_admin = (Path(__file__).parent / "static" / "admin-model-profiles.js").read_text(encoding="utf-8")
        self.assertIn("A5 有效範圍為 200 × 230 mm", profile_admin)
        self.assertIn("座標原點在治具右下角", profile_admin)
        self.assertIn("model-profile-angle", profile_admin)
        self.assertIn("style_id: activeStyleId", profile_admin)
        self.assertNotIn('id="style-x"', admin)
        self.assertNotIn('id="style-y"', admin)
        self.assertNotIn('id="style-w"', admin)
        self.assertNotIn('id="style-h"', admin)
        self.assertIn("送到銳印", source)
        self.assertIn("補綁列印 SKU", source)
        self.assertIn("不會修改營收／成本／庫存資料", source)
        self.assertIn("pc-bind-modal", source)

    def test_fault_statuses_and_printer_status_six_keep_raw_values(self):
        self.save_profile();job = self.prepare();self.assertEqual(self.send(job["id"]).status_code, 200)
        for status in (3, 4, 5, 6, 7, 8, 11, 12, 99):
            app.print_center.store.patch_job(job["id"], {"state": "QUEUED"})
            response = self.callback("task-fixture", status, f"raw-{status}")
            self.assertEqual(response.status_code, 200)
            stored = app.print_center.store.job(job["id"])
            self.assertEqual((stored["vendor_raw_status"], stored["vendor_raw_message"]), (str(status), f"raw-{status}"))
        payload = {"device_id": "device-fixture", "once": "p-once", "time": "1700000002", "status": "6", "msg": "vendor ambiguous six"}
        payload["sign"] = yun_sign(payload["device_id"], "fake-key-never-production", payload["once"], payload["time"])
        self.assertEqual(self.client.post("/api/print/printer-callback", json=payload).status_code, 200)
        with app.print_center.store.connection() as db:
            row = db.execute("SELECT raw_status,raw_message FROM printer_status_events").fetchone()
            self.assertEqual(tuple(row), ("6", "vendor ambiguous six"))

    def test_void_order_cannot_prepare_and_late_callback_does_not_restore(self):
        self.assertEqual(self.client.post("/api/admin/order_action", json={"order_id": self.order_id, "action": "void", "idempotency_key": "void-order-000000001"}).status_code, 200)
        response = self.post("prepare", {"order_id": self.order_id})
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "VOID_ORDER"))
        other = self.create_order();self.order_id = other;self.save_profile();job = self.prepare();self.assertEqual(self.send(job["id"]).status_code, 200)
        self.assertEqual(self.client.post("/api/admin/order_action", json={"order_id": other, "action": "void", "idempotency_key": "void-order-000000002"}).status_code, 200)
        self.assertEqual(self.post("start", {"job_id": job["id"]}).get_json()["code"], "DESKTOP_MANUAL_CONFIRMATION")
        self.assertEqual(self.callback("task-fixture", 2, "late complete").status_code, 200)
        self.assertEqual(app.commerce.store.order(other)["status"], "作廢")

    def test_active_print_job_blocks_permanent_order_delete_and_artwork_cleanup(self):
        self.save_profile()
        job = self.prepare()
        order = app.commerce.store.order(self.order_id)
        artwork = Path(app.SAVE_DIR) / order["print_path"]
        self.assertTrue(artwork.exists())
        self.assertEqual(self.client.post("/api/admin/order_action", json={"order_id": self.order_id, "action": "void", "idempotency_key": "void-delete-00000001"}).status_code, 200)
        blocked = self.client.post("/api/admin/order_action", json={"order_id": self.order_id, "action": "delete", "idempotency_key": "delete-active-000001"})
        self.assertEqual((blocked.status_code, blocked.get_json()["code"]), (409, "ACTIVE_PRINT_JOB"))
        self.assertIsNotNone(app.commerce.store.order(self.order_id))
        self.assertTrue(artwork.exists())
        app.print_center.store.patch_job(job["id"], {"state": "CANCELED", "canceled_at": "2026-09-19T00:00:00+00:00"})
        deleted = self.client.post("/api/admin/order_action", json={"order_id": self.order_id, "action": "delete", "idempotency_key": "delete-terminal-0001"})
        self.assertEqual(deleted.status_code, 200, deleted.get_data(as_text=True))
        self.assertIsNone(app.commerce.store.order(self.order_id))
        self.assertFalse(artwork.exists())


if __name__ == "__main__":
    import subprocess, sys
    subprocess.run([sys.executable, str(Path(__file__).parent / 'test_renderer_recovery.py')],
                   check=True, env={**os.environ, 'RUN_REAL_RENDERER_TEST': '0'})
    subprocess.run([sys.executable, str(Path(__file__).parent / 'test_production_storage.py')], check=True)
    subprocess.run([sys.executable, str(Path(__file__).parent / 'test_print_send_guards.py')], check=True)
    unittest.main(verbosity=2)
