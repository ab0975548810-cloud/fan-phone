"""Print Phase 3.1 A5 Desktop domain, safe vendor handoff, and callbacks."""
from __future__ import annotations
from catalog_products import film_ready, product_type

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from httpx import TransportError
from flask import Response, request, session, url_for

from print_store import ACTIVE_STATES, PrintConflict, PrintStore, utcnow
from print_vendor import (VendorAmbiguous, VendorDisabled, VendorError,
                          YunPrintClient, vendor_order_identity)


_INSTALLED = False
_AUTO_DISPATCHER = None
LEGACY_CRYSTAL_STYLE_ID = "style_1789287807818"
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,100}$")
TERMINAL = {"COMPLETED", "CANCELED", "FAILED"}
STATE_LABELS = {
    "PREPARED": "待送出", "SENDING": "送出中", "QUEUED": "等待銳印確認",
    "STARTING": "舊版啟動狀態", "PRINTING": "打印中", "CANCELING": "取消中",
    "COMPLETED": "完成", "CANCELED": "已取消", "FAILED": "失敗", "UNKNOWN": "狀態待確認",
}
CALLBACK_STATES = {
    "1": "PRINTING", "2": "COMPLETED", "3": "CANCELED",
    "4": "FAILED", "5": "FAILED", "6": "FAILED", "7": "FAILED",
    "8": "FAILED", "11": "FAILED",
}
A5_DESKTOP_METADATA = {
    "workflow": "desktop_manual_confirmation",
    "print_area_mm": {"width": 200, "height": 230},
    "coordinate_origin": "治具右下角",
    "production_format": "PNG",
    "supported_formats": ["PNG", "JPG", "TIF"],
    "transparent_png": True,
    "color_space": "RGB",
    "icc_profile": False,
    "recommended_max_bytes": 20 * 1024 * 1024,
    "recommended_max_pixels": {"width": 8000, "height": 8000},
    "recommended_dpi": {"min": 300, "max": 900},
    "channel": "1",
    "spot_color_managed_by_operator": True,
}


class PrintError(ValueError):
    def __init__(self, code, message, status=409, *, retryable=False, stage=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.stage = stage


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _payload_hash(operation, identity):
    return _hash(json.dumps([operation, identity], ensure_ascii=False, separators=(",", ":")))


def _as_decimal(value, name, *, positive=False):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise PrintError("BAD_PROFILE", f"{name} 格式錯誤", 400)
    if not number.is_finite() or (positive and number <= 0) or number < -10000 or number > 10000:
        raise PrintError("BAD_PROFILE", f"{name} 超出範圍", 400)
    return float(number.quantize(Decimal(".001")))


def _model_style_profile(model, style_id):
    """Resolve an explicit model/style profile, with one-way crystal legacy compatibility."""
    if not isinstance(model, dict) or not style_id:
        return None
    if product_type(model) == "camera_film" and str(model.get("direct_style_id") or "") != str(style_id):
        return None
    profiles = model.get("case_profiles")
    if isinstance(profiles, dict) and style_id in profiles:
        return profiles.get(style_id) if isinstance(profiles.get(style_id), dict) else None
    return model if product_type(model) == "phone_case" and style_id == LEGACY_CRYSTAL_STYLE_ID else None


def _complete_model_style_profile(model, style_id):
    profile = _model_style_profile(model, style_id)
    if not profile:
        return None
    if not str(profile.get("preview_mask_img") or "").strip():
        return None
    if not str(profile.get("print_line_img") or "").strip():
        return None
    try:
        if Decimal(str(profile.get("print_w"))) <= 0 or Decimal(str(profile.get("print_h"))) <= 0:
            return None
    except (InvalidOperation, TypeError, ValueError):
        return None
    return profile


def _safe_payload(payload):
    allowed = ("device_id", "taskid", "status", "msg", "time", "once", "order_id")
    return {key: str(payload.get(key, ""))[:500] for key in allowed if key in payload}


def _public_job(job):
    if not job:
        return None
    hidden = {"artwork_token_nonce", "artwork_path"}
    row = {key: value for key, value in job.items() if key not in hidden}
    row["state_label"] = STATE_LABELS.get(row.get("state"), "未知")
    return row


class PrintService:
    def __init__(self, app_module, *, store=None, client=None):
        self.app = app_module
        self.store = store or PrintStore(app_module)
        self.client = client or YunPrintClient()

    def _auto_new_orders_since(self):
        raw = os.environ.get("PRINT_AUTO_NEW_ORDERS_SINCE", "").strip()
        if not raw:
            return None
        if not re.fullmatch(r"[1-9][0-9]{9}", raw) or not callable(
                getattr(getattr(self.app, "SUPABASE", None), "claim_print_handoffs_since", None)):
            raise ValueError("Auto print cutoff requires a valid Unix second and native PostgreSQL")
        return int(raw)

    @property
    def auto_ready(self):
        if not (self.client.auto_enabled and self.vendor_ready):
            return False
        try:
            self._auto_new_orders_since()
        except ValueError:
            return False
        return True

    def _auto_after_cutoff(self, order_id, cutoff):
        order = self.app.commerce.store.order(order_id)
        if not order:
            return False
        stamp = order.get("created_at_unix")
        return type(stamp) is int and stamp >= cutoff

    def _claim_auto_handoffs(self):
        cutoff = self._auto_new_orders_since()
        if cutoff is None:
            return self.store.claim_handoffs(limit=1, lease_seconds=600)
        return self.app.SUPABASE.claim_print_handoffs_since(cutoff, 1, 600)

    @property
    def vendor_ready(self):
        if not self.client.ready:
            return False
        secret = os.environ.get("PRINT_ARTWORK_TOKEN_SECRET", "").strip()
        public_url = os.environ.get("PRINT_PUBLIC_BASE_URL", "").strip()
        try:
            parsed = urlsplit(public_url)
        except ValueError:
            return False
        return bool(len(secret) >= 32 and parsed.scheme == "https" and parsed.netloc and not parsed.username and not parsed.password)

    def _order(self, order_id):
        order = self.app.commerce.store.order(order_id)
        if not order:
            raise PrintError("ORDER_NOT_FOUND", "找不到這筆訂單", 404)
        return order

    def _finance(self, order_id):
        return (self.app.commerce.read().get("order_finance") or {}).get(order_id) or {}

    @staticmethod
    def _sku_candidates(order, commerce, shop):
        model_id = str(order.get("model_id") or "")
        style_id = str(order.get("style_id") or "")
        models = {str(row.get("id") or ""): row.get("name") or "" for row in (shop.get("models") or [])}
        styles = {str(row.get("id") or ""): row.get("name") or "" for row in (shop.get("styles") or [])}
        result = []
        for sku in commerce.get("skus") or []:
            if not sku.get("active", True):
                continue
            if str(sku.get("model_id") or "") != model_id or str(sku.get("style_id") or "") != style_id:
                continue
            result.append({
                "id": str(sku.get("id") or ""), "model_id": model_id, "style_id": style_id,
                "model": models.get(model_id) or order.get("model_name") or model_id,
                "style": styles.get(style_id) or str(order.get("style_name") or "").split("・", 1)[0] or style_id,
                "color": str(sku.get("color") or ""),
            })
        return [row for row in result if row["id"]]

    @staticmethod
    def _suggested_sku(order, candidates):
        if len(candidates) == 1:
            return candidates[0]["id"]
        style_name = str(order.get("style_name") or "")
        color_hint = style_name.rsplit("・", 1)[1].strip() if "・" in style_name else ""
        matches = [row for row in candidates if color_hint and row["color"].casefold() == color_hint.casefold()]
        return matches[0]["id"] if len(matches) == 1 else ""

    def save_binding(self, payload):
        order_id = str(payload.get("order_id") or "").strip()
        sku_id = str(payload.get("sku_id") or "").strip()
        if not order_id or not sku_id or len(order_id) > 200 or len(sku_id) > 200:
            raise PrintError("BAD_BINDING", "缺少有效的訂單或 SKU 識別", 400)
        order = self._order(order_id)
        self._assert_order_printable(order, needs_artwork=False)
        if self._finance(order_id).get("sku_id"):
            raise PrintError("FINANCE_SKU_EXISTS", "此訂單已有不可變更的財務 SKU 快照")
        if self.store.active_job(order_id):
            raise PrintError("BINDING_LOCKED", "此訂單已有列印任務，不能變更列印 SKU")
        commerce = self.app.commerce.read()
        shop = self.app.cloud_get_json("shop_data", self.app.DATA_FILE, self.app.DEFAULT_SHOP_DATA)
        candidates = self._sku_candidates(order, commerce, shop)
        if sku_id not in {row["id"] for row in candidates}:
            raise PrintError("INVALID_PRINT_SKU", "所選 SKU 不屬於這筆訂單的型號與系列", 400)
        return self.store.save_binding(order_id, sku_id)

    def _assert_order_printable(self, order, *, needs_artwork=True):
        if order.get("status") == "作廢":
            raise PrintError("VOID_ORDER", "作廢訂單不可建立或啟動列印任務")
        if needs_artwork and not order.get("print_path"):
            raise PrintError("PRINT_FILE_REQUIRED", "缺少高清生產圖，無法準備列印")

    def _assert_style_configured(self, order):
        model_id = str(order.get("model_id") or "").strip()
        style_id = str(order.get("style_id") or "").strip()
        shop = self.app.cloud_get_json("shop_data", self.app.DATA_FILE, self.app.DEFAULT_SHOP_DATA)
        model = next((row for row in (shop.get("models") or [])
                      if str(row.get("id") or "") == model_id), None)
        profile = _complete_model_style_profile(model, style_id)
        if model and product_type(model) == "camera_film":
            style = next((s for s in shop.get("styles", []) if str(s.get("id")) == style_id), None)
            if not film_ready(model, style):
                profile = None
        if not profile:
            raise PrintError(
                "PRODUCTION_STYLE_NOT_CONFIGURED",
                "這筆訂單的型號與殼款尚未完成生產設定，禁止建立或送出列印任務。",
            )
        return profile

    def _materialize_sku_profile(self, order, sku_id):
        """Derive a missing color SKU row from its configured model/style geometry."""
        source = self._assert_style_configured(order)
        existing = self.store.profile(sku_id)
        if existing:
            return existing
        commerce = self.app.commerce.read()
        sku = next((row for row in (commerce.get("skus") or [])
                    if str(row.get("id") or "") == str(sku_id)), None)
        if (not sku or sku.get("active") is False
                or str(sku.get("model_id") or "") != str(order.get("model_id") or "")
                or str(sku.get("style_id") or "") != str(order.get("style_id") or "")):
            raise PrintError("PROFILE_MISSING", "找不到可套用生產設定的商品 SKU")
        return self.store.materialize_profile({
            "sku_id": str(sku_id),
            "width_mm": _as_decimal(source.get("print_w"), "寬度", positive=True),
            "height_mm": _as_decimal(source.get("print_h"), "高度", positive=True),
            "left_mm": _as_decimal(source.get("print_x", 0), "水平定位 X"),
            "top_mm": _as_decimal(source.get("print_y", 0), "垂直定位 Y"),
            "angle": _as_decimal(source.get("print_angle", 0), "角度"),
            "copies": 1,
            "spot_color": "",
            "channel": "1",
        })

    def _download_artwork(self, path):
        if not path:
            raise PrintError("PRINT_FILE_REQUIRED", "找不到高清生產圖")
        if self.app.USE_SUPABASE:
            from production_storage import download_artwork
            raw = download_artwork(self.app, path)
        else:
            full = os.path.join(self.app.SAVE_DIR, path)
            try:
                with open(full, "rb") as handle:
                    raw = handle.read()
            except OSError as exc:
                raise PrintError("PRINT_FILE_MISSING", "高清生產圖不存在", 404) from exc
        if not raw or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise PrintError("PRINT_FILE_INVALID", "高清生產圖不是有效 PNG", 422)
        return raw

    def _token_secret(self):
        configured = os.environ.get("PRINT_ARTWORK_TOKEN_SECRET", "").strip()
        if configured:
            if self.client.enabled and len(configured) < 32:
                raise PrintError("PRINT_TOKEN_NOT_CONFIGURED", "生產圖存取密鑰至少需要 32 個字元", 503)
            return configured.encode("utf-8")
        if self.client.enabled:
            raise PrintError("PRINT_TOKEN_NOT_CONFIGURED", "啟用雲打印前必須明確設定生產圖存取密鑰", 503)
        return str(self.app.app.secret_key).encode("utf-8")

    def artwork_token(self, job):
        expires = job.get("artwork_token_expires_at")
        if not expires:
            raise PrintError("ARTWORK_TOKEN_INACTIVE", "生產圖連結尚未啟用", 403)
        stamp = int(datetime.fromisoformat(str(expires).replace("Z", "+00:00")).timestamp())
        material = f"{job['id']}|{job['artwork_path']}|{job['artwork_token_nonce']}|{stamp}"
        digest = hmac.new(self._token_secret(), material.encode("utf-8"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

    def verify_artwork_token(self, job, supplied):
        if not job or job.get("state") in TERMINAL or not job.get("artwork_token_expires_at"):
            return False
        try:
            expiry = datetime.fromisoformat(str(job["artwork_token_expires_at"]).replace("Z", "+00:00"))
        except ValueError:
            return False
        if expiry <= datetime.now(timezone.utc):
            return False
        try:
            expected = self.artwork_token(job)
        except PrintError:
            return False
        return bool(supplied and hmac.compare_digest(expected, str(supplied)))

    @staticmethod
    def _auto_key(operation, identity):
        return f"auto-{operation}-{_hash(identity)[:48]}"

    @staticmethod
    def _handoff_ref(order_id):
        return _hash(str(order_id or ""))[:12]

    def _handoff_log(self, level, event, handoff, **fields):
        payload = {
            "event": event,
            "order_ref": self._handoff_ref(handoff.get("order_id")),
            "attempt": int(handoff.get("attempt_count") or 0),
            **{key: value for key, value in fields.items()
               if value is not None},
        }
        getattr(self.app.app.logger, level)(
            "print_handoff %s", json.dumps(payload, separators=(",", ":")))

    @staticmethod
    def _handoff_retry_seconds(handoff):
        attempt = max(1, int(handoff.get("attempt_count") or 1))
        base = min(900, 5 * (2 ** min(attempt - 1, 7)))
        jitter = int(_hash(str(handoff.get("id") or ""))[:2], 16) % max(1, base // 4)
        return min(900, base + jitter)

    def _try_finish_handoff(self, handoff, state, **fields):
        try:
            return self.store.finish_handoff(
                handoff["id"], handoff["lease_token"], state, **fields)
        except Exception as exc:
            self._handoff_log(
                "error", "state_write_failed", handoff, state=state,
                code=type(exc).__name__.upper()[:100])
            return {"ok": False, "code": "STATE_WRITE_FAILED"}

    def recover_auto_handoffs_once(self, limit=20):
        """Turn atomic checkout outbox rows into one durable PREPARED job.

        Only the exact release marker is claimable. Legacy rows are REVIEW-only
        and never enter this method, including after restarts or redeploys.
        """
        # A disabled or incompletely configured vendor is an operator pause,
        # not a failed preflight. Leave the durable row PENDING so a later
        # process with valid settings can claim it without consuming attempts.
        if not self.auto_ready:
            return []
        # Claim only work that can start now. Leasing a batch before sequential
        # Storage reads/rendering lets later items expire before they even start.
        limit = max(1, min(int(limit), 50))
        handoffs = self._claim_auto_handoffs()
        if not handoffs:
            return []
        try:
            commerce = self.app.commerce.read()
        except Exception as exc:
            for handoff in handoffs:
                try:
                    self.store.finish_handoff(
                        handoff["id"], handoff["lease_token"], "RETRY",
                        error_code="COMMERCE_UNAVAILABLE",
                        retry_seconds=self._handoff_retry_seconds(handoff))
                except Exception:
                    self.app.app.logger.exception(
                        "print_handoff lease release failed order_ref=%s",
                        self._handoff_ref(handoff.get("order_id")))
            raise exc

        requests = commerce.get("requests") or {}
        results = []
        def claimed_in_turn():
            yield handoffs[0]
            for _ in range(limit - 1):
                following = self._claim_auto_handoffs()
                if not following:
                    break
                yield following[0]

        for handoff in claimed_in_turn():
            try:
                age_seconds = None
                try:
                    created = datetime.fromisoformat(
                        str(handoff.get("created_at") or "").replace("Z", "+00:00"))
                    if created.tzinfo is not None:
                        age_seconds = max(0, int((datetime.now(timezone.utc) - created).total_seconds()))
                except (TypeError, ValueError):
                    pass
                self._handoff_log(
                    "warning" if (age_seconds or 0) >= 60 else "info",
                    "marker_claimed", handoff, pending_age_seconds=age_seconds)
                receipt_key = str(handoff.get("request_key") or "")
                if receipt_key not in requests:
                    # A checkout may commit while a preceding render is busy.
                    requests = self.app.commerce.read().get("requests") or {}
                receipt = requests.get(receipt_key) or {}
                marker = receipt.get("auto_print_handoff_v1") or {}
                response = receipt.get("response") or {}
                valid = (
                    handoff.get("marker_version") == "auto-print-handoff-v1"
                    and receipt.get("auto_print_v1") is True
                    and marker.get("version") == "auto-print-handoff-v1"
                    and str(marker.get("order_id") or "") == str(handoff.get("order_id") or "")
                    and str(response.get("order_id") or "") == str(handoff.get("order_id") or "")
                )
                if not valid:
                    self._try_finish_handoff(
                        handoff, "REVIEW", error_code="INVALID_ATOMIC_MARKER")
                    self._handoff_log("warning", "marker_rejected", handoff,
                                      code="INVALID_ATOMIC_MARKER")
                    continue
                started = time.monotonic()
                result = self.enqueue_auto(str(handoff["order_id"]))
                elapsed_ms = round((time.monotonic() - started) * 1000)
                if elapsed_ms >= 1000:
                    self._handoff_log("warning", "auto_prepare_timing", handoff,
                                      queue_age_seconds=age_seconds, elapsed_ms=elapsed_ms)
                if result.get("status") != "prepared":
                    code = str(result.get("reason") or "PREFLIGHT_REVIEW")[:100]
                    self._try_finish_handoff(
                        handoff, "REVIEW", error_code=code)
                    self._handoff_log("warning", "preflight_review", handoff,
                                      code=code)
                    continue
                job = result["job"]
                finished = self._try_finish_handoff(
                    handoff, "PREPARED",
                    prepared_job_id=job["id"])
                if not finished.get("ok"):
                    continue
                self._handoff_log("info", "prepared", handoff,
                                  job_ref=_hash(str(job["id"]))[:12])
                results.append(job)
            except (PrintError, PrintConflict) as exc:
                retryable = getattr(exc, "retryable", False)
                state = ("FAILED" if int(handoff.get("attempt_count") or 0) >= 8
                         else "RETRY") if retryable else "REVIEW"
                self._try_finish_handoff(
                    handoff, state, error_code=exc.code,
                    retry_seconds=self._handoff_retry_seconds(handoff) if state == "RETRY" else None)
                self._handoff_log("warning", "preflight_retry" if retryable else "preflight_review", handoff,
                                  state=state, code=exc.code, stage=getattr(exc, "stage", None))
            except Exception as exc:
                attempt = int(handoff.get("attempt_count") or 0)
                state = "FAILED" if attempt >= 8 else "RETRY"
                code = type(exc).__name__.upper()[:100]
                self._try_finish_handoff(
                    handoff, state,
                    error_code=code,
                    retry_seconds=(self._handoff_retry_seconds(handoff)
                                   if state == "RETRY" else None))
                self._handoff_log("error", "recovery_failed", handoff,
                                  state=state, code=code)
        return results

    def enqueue_auto(self, order_id):
        """Durably prepare a committed order for asynchronous receiveTask."""
        if not self.client.auto_enabled:
            return {"status": "skipped", "reason": "AUTO_PRINT_DISABLED"}
        if not self.vendor_ready:
            return {"status": "skipped", "reason": "VENDOR_NOT_READY"}
        order = self._order(order_id)
        self._assert_order_printable(order)
        try:
            self._assert_style_configured(order)
        except PrintError as exc:
            return {"status": "skipped", "reason": exc.code}
        sku_id = str(self._finance(order_id).get("sku_id") or "")
        if not sku_id:
            return {"status": "skipped", "reason": "FINANCE_SKU_REQUIRED"}
        if not self._materialize_sku_profile(order, sku_id):
            return {"status": "skipped", "reason": "PROFILE_MISSING"}
        job = self.prepare(order_id, self._auto_key("prepare", order_id))
        self.wake_dispatcher()
        return {"status": "prepared", "job": job}

    def checkout_auto_eligible(self, order_id, checkout_key):
        request_row = (self.app.commerce.read().get("requests") or {}).get(checkout_key) or {}
        response = request_row.get("response") or {}
        return bool(
            request_row.get("auto_print_v1") is True
            and (request_row.get("auto_print_handoff_v1") or {}).get("version") == "auto-print-handoff-v1"
            and str((request_row.get("auto_print_handoff_v1") or {}).get("order_id") or "") == str(order_id)
            and str(response.get("order_id") or "") == str(order_id)
        )

    def dispatch_auto_once(self):
        """Drain durable auto markers once; safe across retries and processes."""
        if not self.auto_ready:
            return []
        # New outbox recovery and sending already-PREPARED, validated jobs are
        # independent stages. A transient commerce/Storage failure during
        # recovery must not starve unrelated safe send requests. The DB-backed
        # claim and ambiguity guards in send() still decide every vendor call.
        try:
            self.recover_auto_handoffs_once(limit=1)
        except Exception:
            self.app.app.logger.exception(
                "Automatic handoff recovery failed; proceeding with already prepared jobs")
        results = []
        cutoff = self._auto_new_orders_since()
        ready_jobs = (self.store.auto_prepared_jobs() if cutoff is None else
                      self.store.auto_prepared_jobs(
                          eligible_order=lambda order_id: self._auto_after_cutoff(order_id, cutoff)))
        for job in ready_jobs:
            if not self.auto_ready:
                break
            try:
                send_type = "send-recovery" if job.get("_auto_recovery") else "send"
                results.append(self.send(job["id"], self._auto_key(send_type, job["id"])))
            except (PrintError, PrintConflict) as exc:
                self.app.app.logger.warning(
                    "Automatic receiveTask did not complete for %s: %s", job["id"], exc)
            except Exception:
                self.app.app.logger.exception("Automatic print dispatch failed for %s", job["id"])
        return results

    def wake_dispatcher(self):
        dispatcher = globals().get("_AUTO_DISPATCHER")
        if dispatcher:
            dispatcher.wake()

    def _assert_handoff_review_clear(self, order_id):
        row = self.store.handoffs_for_orders([order_id]).get(str(order_id))
        if row and (row.get("state") == "REVIEW" or row.get("marker_version") == "legacy-auto-print-v1"):
            raise PrintError("HANDOFF_REVIEW_REQUIRED", "歷史漏單或交接需人工核對；一般準備／重推／送出已封鎖，不能直接補送")

    def _assert_no_prior_physical_activity(self, order_id):
        self._assert_handoff_review_clear(order_id)
        """Ordinary prepare/retry/send cannot cross evidence of physical output."""
        for attempt in self.store.jobs_for_order(order_id):
            if (str(attempt.get("state") or "") in ("PRINTING", "COMPLETED")
                    or str(attempt.get("vendor_raw_status") or "") in ("1", "2")
                    or attempt.get("started_at") or attempt.get("completed_at")
                    or str(attempt.get("ambiguous_operation") or "") == "prior_attempt_activity"):
                raise PrintError(
                    "REPRINT_REQUIRED",
                    "已有列印中或完成的歷史嘗試；為避免重複打印，只能使用未來獨立的重印流程",
                )
            if attempt.get("manual_independent") and (
                    attempt.get("state") in ACTIVE_STATES or attempt.get("ambiguous_operation")):
                raise PrintError("RECONCILE_REQUIRED", "已有獨立人工重印進行中或狀態待確認，禁止自動重複送印")

    def _create_prepared_attempt(self, order_id):
        """Run the one canonical preflight/render path and create one attempt."""
        order = self._order(order_id)
        self._assert_order_printable(order)
        self._assert_no_prior_physical_activity(order_id)
        finance = self._finance(order_id)
        sku_id = str(finance.get("sku_id") or "")
        legacy_binding = None
        if not sku_id:
            legacy_binding = self.store.binding(order_id)
            sku_id = str((legacy_binding or {}).get("sku_id") or "")
            commerce = self.app.commerce.read()
            shop = self.app.cloud_get_json("shop_data", self.app.DATA_FILE, self.app.DEFAULT_SHOP_DATA)
            candidates = self._sku_candidates(order, commerce, shop)
            if not sku_id or sku_id not in {row["id"] for row in candidates}:
                raise PrintError("SKU_BINDING_REQUIRED", "舊訂單必須先明確補綁列印 SKU")
        profile = self._materialize_sku_profile(order, sku_id)
        if not profile:
            raise PrintError("PROFILE_MISSING", "請先到「品牌及型號」儲存此型號的列印參數")
        dispatch_profile = self._physical_film_profile(order, profile)
        path, raw = self._canonical_artwork(order, profile)
        return self.store.create_job(
            {**order, "print_path": path}, sku_id, dispatch_profile, hashlib.sha256(raw).hexdigest(),
            secrets.token_urlsafe(18),
        )

    def _canonical_artwork(self, order, profile):
        from editable_stickers import ProductionRenderError, configured as editable_contract, render as render_editable
        if editable_contract(order.get("design_json")):
            try:
                path, raw, _ = render_editable(self.app, order, profile, self._download_artwork)
            except ProductionRenderError as exc:
                raise PrintError(exc.code, "生產圖無法重建：" + str(exc),
                                 503 if exc.retryable else 422,
                                 retryable=exc.retryable, stage=exc.stage) from exc
            except (ValueError, OSError) as exc:
                raise PrintError("PRODUCTION_REBUILD_FAILED", "生產圖無法重建：" + str(exc), 422) from exc
            return path, raw
        if isinstance(order.get("design_json"), dict) and order["design_json"].get("render_contract_version"):
            raise PrintError("PRODUCTION_REBUILD_FAILED", "生產圖無法重建：不支援此生產結構版本", 422)
        return order["print_path"], self._download_artwork(order["print_path"])

    @staticmethod
    def _physical_film_profile(order, profile):
        from physical_film import profile_for_dispatch
        design = order.get('design_json')
        frame = (design.get('production') or {}).get('filmFrame') if isinstance(design, dict) else None
        try:
            return profile_for_dispatch(profile, frame)
        except ValueError as exc:
            raise PrintError('PRODUCTION_GEOMETRY_MISMATCH', str(exc), 422, stage='geometry') from exc

    def prepare(self, order_id, key):
        self._assert_handoff_review_clear(order_id)
        fingerprint = _payload_hash("prepare", order_id)
        prior = self.store.request(key)
        if prior:
            if prior["operation"] != "prepare" or prior["request_hash"] != fingerprint:
                raise PrintConflict("IDEMPOTENCY_CONFLICT", "同一操作識別已用於不同列印操作")
            job = self.store.job(prior.get("job_id"))
            if job:
                return job
        job = self._create_prepared_attempt(order_id)
        owner, _ = self.store.claim_request(key, "prepare", job["id"], fingerprint)
        if owner:
            self.store.finish_request(key, "COMPLETED", {"job_id": job["id"]})
        return self.store.job(job["id"])

    def retry(self, job_id, key):
        fingerprint = _payload_hash("retry", job_id)
        prior_request = self.store.request(key)
        if prior_request:
            # print_requests has an existing production CHECK constraint and
            # this scoped change intentionally has no migration. A retry is a
            # fresh prepare attempt, with a retry-specific request hash.
            if (prior_request["operation"] != "prepare"
                    or prior_request["request_hash"] != fingerprint):
                raise PrintConflict("IDEMPOTENCY_CONFLICT", "同一操作識別已用於不同列印操作")
            replay = self.store.job(prior_request.get("job_id"))
            if replay:
                return replay

        prior = self.store.job(job_id)
        if not prior:
            raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
        latest = self.store.latest_job(prior["order_id"])
        if not latest or str(latest.get("id") or "") != str(job_id):
            raise PrintError("STALE_PRINT_ATTEMPT", "只能重推這筆訂單最新的列印嘗試")
        state = str(prior.get("state") or "")
        if state == "UNKNOWN":
            raise PrintError("RECONCILE_REQUIRED", "結果不明，必須先查核雲端，禁止重推")
        if state in ("PRINTING", "COMPLETED"):
            raise PrintError("REPRINT_REQUIRED", "已開始或已完成列印，必須使用未來獨立的重印流程")
        if state not in ("FAILED", "CANCELED"):
            raise PrintError("BAD_PRINT_STATE", "只有明確失敗或已取消的最新任務可以重推")
        order = self._order(prior["order_id"])
        self._assert_order_printable(order)
        if self.store.active_job(prior["order_id"]):
            raise PrintError("ACTIVE_PRINT_JOB", "這筆訂單已有進行中的列印任務")

        job = self._create_prepared_attempt(prior["order_id"])
        owner, claimed = self.store.claim_request(
            key, "prepare", job["id"], fingerprint)
        if not owner:
            replay = self.store.job(claimed.get("job_id"))
            if replay:
                return replay
        else:
            self.store.finish_request(key, "COMPLETED", {
                "job_id": job["id"], "retried_job_id": job_id,
            })
        return self.store.job(job["id"])

    @staticmethod
    def _strict_vendor_task_rows(value):
        """Fail closed for malformed getAllTasks data, unlike display-only parsing.

        The vendor can return list/tasks/rows/data wrappers or a single task.
        Empty lists are allowed; unknown/malformed rows are *not* evidence that
        the old task is absent.
        """
        for _depth in range(5):
            if isinstance(value, list):
                if any(not isinstance(row, dict) or not any(
                        str(row.get(field) or "").strip()
                        for field in ("taskid", "task_id", "order_id"))
                        for row in value):
                    return None
                return value
            if not isinstance(value, dict):
                return None
            wrapped = next((field for field in ("list", "tasks", "rows", "data")
                            if field in value), None)
            if wrapped:
                value = value[wrapped]
                continue
            if any(str(value.get(field) or "").strip()
                   for field in ("taskid", "task_id", "order_id")):
                return [value]
            return None
        return None

    def _assert_vendor_tasks_absent(self, attempts):
        """A fresh, structurally valid vendor pending-list check, never historical proof."""
        if not self.client.ready:
            raise PrintError("VENDOR_DISABLED", "銳印目前未連線，禁止重送", 503)
        try:
            vendor_data = self.client.get_all_tasks()
        except (VendorDisabled, VendorError, VendorAmbiguous) as exc:
            raise PrintError("RECONCILE_FAILED", "銳印即時查核失敗，為避免重複列印，本次沒有解鎖", 503) from exc
        verified_rows = self._strict_vendor_task_rows(vendor_data)
        if verified_rows is None:
            raise PrintError("RECONCILE_FAILED", "銳印清單格式無法驗證，禁止重新推送", 503)
        for attempt in attempts:
            taskid = str(attempt.get("vendor_taskid") or "")
            identity = vendor_order_identity(attempt)
            for row in verified_rows:
                remote_task = str(row.get("taskid") or row.get("task_id") or "")
                remote_order = str(row.get("order_id") or "")
                if (taskid and remote_task == taskid) or remote_order in (
                        identity, str(attempt["order_id"])):
                    raise PrintError("VENDOR_TASK_STILL_EXISTS",
                                     "銳印雲端仍找到舊任務，禁止重送；請先處理舊 Task ID")

    def manual_retry_missing(self, job_id, key, vendor_taskid, confirmation, actor):
        """Operator-attested UNKNOWN recovery; never auto-approved by vendor queue absence.

        The vendor only exposes *pending* tasks: an empty list is insufficient
        without an operator's explicit check of Ruiyin history and output.
        The SQL/SQLite transition takes the per-order callback/send lock and
        preserves the accepted old task ID, its raw status and an audit event.
        The new attempt then uses the existing production-artwork retry path.
        """
        if (confirmation != "VERIFIED_RUIYIN_HISTORY_AND_NO_PHYSICAL_OUTPUT"
                or not str(vendor_taskid or "").strip()):
            raise PrintError("BAD_CONFIRMATION", "請輸入舊 Task ID 並確認已核對銳印歷史與實體輸出", 400)
        vendor_taskid = str(vendor_taskid).strip()
        actor = str(actor or "authenticated_admin")[:100].strip() or "authenticated_admin"
        prior = self.store.job(job_id)
        if not prior:
            raise PrintError("JOB_NOT_FOUND", "找不到原列印嘗試", 404)
        if str(prior.get("vendor_taskid") or "") != vendor_taskid:
            raise PrintError("BAD_CONFIRMATION", "輸入的 Task ID 與原列印任務不相符", 400)
        self._assert_no_prior_physical_activity(prior["order_id"])
        order = self._order(prior["order_id"])
        self._assert_order_printable(order)

        # Same key may be retried after a network disconnect or after audit
        # committed but building a new PREPARED artwork attempt failed.
        audit_key = "operator-missing:" + key
        existing = self.store.event("print_events", audit_key)
        if not existing:
            latest = self.store.latest_job(prior["order_id"])
            if not latest or str(latest.get("id") or "") != str(job_id):
                raise PrintError("STALE_PRINT_ATTEMPT", "列印嘗試已變更，請重新整理", 409)
            if prior.get("state") != "UNKNOWN" or prior.get("ambiguous_operation"):
                raise PrintError("RECONCILE_REQUIRED", "只能對已查核、沒有其他歧義的 UNKNOWN 任務進行人工確認")
            if not prior.get("sent_at") or not prior.get("last_reconciled_at"):
                raise PrintError("RECONCILE_REQUIRED", "請先執行一次銳印查核，再人工確認")
            self._assert_vendor_tasks_absent([prior])

        decision = self.store.attest_unknown_missing(
            job_id, key, vendor_taskid, actor, confirmation)
        if not decision.get("ok"):
            code = str(decision.get("code") or "PRINT_UNAVAILABLE")
            messages = {
                "REPRINT_REQUIRED": "已發現列印中／完成的證據，禁止重送",
                "STALE_PRINT_ATTEMPT": "任務已更新，請重新整理",
                "RECONCILE_REQUIRED": "任務有未釐清狀態，請先查核",
                "BAD_CONFIRMATION": "人工確認資料不符，請重新核對 Task ID",
                "IDEMPOTENCY_CONFLICT": "這次操作識別已用於其他確認",
                "JOB_NOT_FOUND": "找不到原列印任務",
            }
            raise PrintError(code, messages.get(code, "人工確認未完成，任務未解鎖"),
                             503 if code == "PRINT_UNAVAILABLE" else 409)

        self._assert_no_prior_physical_activity(prior["order_id"])
        latest = self.store.latest_job(prior["order_id"])
        if (latest and latest["id"] != job_id):
            if int(latest.get("attempt_no") or 0) == int(prior.get("attempt_no") or 0) + 1:
                return latest
            raise PrintError("STALE_PRINT_ATTEMPT", "這筆訂單已有其他較新的列印任務")
        return self._create_prepared_attempt(prior["order_id"])

    def save_model_profiles(self, payload):
        shop = payload.get("shop_data")
        model_id = str(payload.get("model_id") or "").strip()
        style_id = str(payload.get("style_id") or "").strip()
        if (not isinstance(shop, dict) or not isinstance(shop.get("models"), list)
                or not isinstance(shop.get("styles"), list) or not model_id or not style_id):
            raise PrintError("BAD_MODEL_PROFILE", "型號與殼款列印參數格式錯誤", 400)
        model = next((row for row in (shop.get("models") or [])
                      if str(row.get("id") or "") == model_id), None)
        if not model:
            raise PrintError("BAD_MODEL_PROFILE", "找不到要儲存的型號", 400)
        if not any(str(row.get("id") or "") == style_id for row in (shop.get("styles") or [])):
            raise PrintError("BAD_MODEL_PROFILE", "找不到要儲存的殼款", 400)
        style = next(row for row in shop["styles"] if str(row.get("id") or "") == style_id)
        if not film_ready(model, style):
            raise PrintError("BAD_MODEL_PROFILE", "請確認獨立商品、售價與完整生產設定；底膜不可使用手機殼款式或顏色", 400)
        source_profile = _complete_model_style_profile(model, style_id)
        if not source_profile:
            raise PrintError("BAD_MODEL_PROFILE", "預覽遮罩、打印線圖與列印尺寸必須完整", 400)
        from physical_film import KEY, calibrate
        if KEY in source_profile:
            from editable_stickers import public_image
            try:
                if product_type(model) != 'camera_film':
                    raise ValueError('固定毫米出血只適用於鏡頭底膜')
                calibrate(source_profile, public_image(self.app, source_profile['preview_mask_img']),
                          public_image(self.app, source_profile['print_line_img']))
            except (ValueError, OSError) as exc:
                raise PrintError("BAD_FILM_FRAME", str(exc), 400) from exc
        profile_values = {
            "width_mm": _as_decimal(source_profile.get("print_w"), "寬度", positive=True),
            "height_mm": _as_decimal(source_profile.get("print_h"), "高度", positive=True),
            "left_mm": _as_decimal(source_profile.get("print_x", 0), "水平定位 X"),
            "top_mm": _as_decimal(source_profile.get("print_y", 0), "垂直定位 Y"),
            "angle": _as_decimal(source_profile.get("print_angle", 0), "角度"),
        }
        # Catalog CAS must succeed before materializing missing commerce SKUs.
        try:
            version = self.app.cloud_compare_and_swap_json(
                "shop_data", self.app.DATA_FILE, shop, payload.get("expected_version"))
        except self.app.StaleDataError as exc:
            raise PrintError(exc.code, str(exc), exc.status) from exc
        stage = "商品 SKU"
        try:
            self.app.commerce.sync_skus()
            commerce_after = self.app.commerce.read()
            active_skus = [row for row in (commerce_after.get("skus") or [])
                       if row.get("active") is not False
                       and str(row.get("model_id") or "") == model_id
                       and str(row.get("style_id") or "") == style_id]
            stage = "正式列印參數"
            current = {row["sku_id"]: row for row in self.store.profiles()}
            profiles = []
            for sku in active_skus:
                sku_id = str(sku.get("id") or "").strip()
                if not sku_id:
                    continue
                old = current.get(sku_id) or {}
                profiles.append({
                    "sku_id": sku_id,
                    **profile_values,
                    "copies": int(old.get("copies") or 1),
                    "spot_color": "",
                    "channel": "1",
                })
            saved = self.store.save_profiles(profiles)
        except Exception as exc:
            self.app.app.logger.exception("Model production profile sync failed")
            error = PrintError(
                "PROFILE_SYNC_FAILED",
                f"型號資料已儲存，但{stage}同步失敗；請勿關閉視窗並再次按儲存。",
                503,
            )
            error.version = version
            raise error from exc
        return {"model_id": model_id, "style_id": style_id, "synced_skus": len(saved), "version": version}

    def snapshot_profile(self, job_id, key):
        job = self.store.job(job_id)
        if job and job.get("manual_independent") and getattr(self.app, "POSTGRES_MODE", False):
            from uploaded_reprint import MODE
            audits = self.app.SUPABASE.table("print_events").select("payload_json").eq(
                "job_id", job_id).eq("event_type", "MANUAL_REPRINT_AUTHORIZED").execute().data
            if any(isinstance(a.get("payload_json"), dict) and a["payload_json"].get("mode") == MODE for a in audits):
                raise PrintError("PROFILE_LOCKED", "上傳補印參數已鎖定，不可套用其他定位")

        if not job:
            raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
        fingerprint = _payload_hash("profile_snapshot", job_id)
        owner, prior = self.store.claim_request(key, "profile_snapshot", job_id, fingerprint)
        if not owner:
            return self.store.job(job_id)
        if job["state"] != "PREPARED" or job.get("vendor_taskid"):
            self.store.finish_request(key, "FAILED", {"code": "PROFILE_LOCKED"})
            raise PrintError("PROFILE_LOCKED", "只有尚未送出的任務可明確套用列印參數")
        profile = self.store.profile(job.get("sku_id"))
        if not profile:
            self.store.finish_request(key, "FAILED", {"code": "PROFILE_MISSING"})
            raise PrintError("PROFILE_MISSING", "列印參數未設定")
        order = self.app.commerce.store.order(job["order_id"]) or {}
        from order_designs import Revisions
        if order.get("remake_source_id") and any(
            (row["document"].get("production") or {}).get("filmFrame")
            for row in Revisions(self.app).rows(order["id"])
        ):
            self.store.finish_request(key, "FAILED", {"code": "PROFILE_LOCKED"})
            raise PrintError("PROFILE_LOCKED", "固定毫米底膜重製單使用原列印任務定位")
        try:
            profile = self._physical_film_profile(order, profile)
        except PrintError:
            self.store.finish_request(key, "FAILED", {"code": "PRODUCTION_GEOMETRY_MISMATCH"})
            raise
        fields = {name: profile[name] for name in ("width_mm", "height_mm", "left_mm", "top_mm", "copies", "spot_color", "channel", "angle")}
        fields["profile_complete"] = True
        updated = self.store.patch_job(job_id, fields, ("PREPARED",))
        self.store.finish_request(key, "COMPLETED", {"job_id": job_id})
        return updated

    def _existing_operation(self, key, operation, job_id, fingerprint):
        prior = self.store.request(key)
        if not prior:
            return None
        if prior["operation"] != operation or prior["request_hash"] != fingerprint or str(prior.get("job_id") or "") != job_id:
            raise PrintConflict("IDEMPOTENCY_CONFLICT", "同一操作識別已用於不同列印操作")
        return self.store.job(job_id)

    def _base_url(self):
        configured = os.environ.get("PRINT_PUBLIC_BASE_URL", "").strip()
        if self.client.enabled:
            try:
                parsed = urlsplit(configured)
            except ValueError:
                parsed = None
            if not parsed or parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise PrintError("PRINT_PUBLIC_URL_INVALID", "啟用雲打印前必須明確設定無帳密的 HTTPS public URL", 503)
            base = configured.rstrip("/")
        else:
            base = (configured or request.host_url).strip().rstrip("/")
        return base

    @staticmethod
    def _retry_send_db(operation, *args):
        """Retry only an idempotent database operation, never a vendor request."""
        for attempt in range(3):
            try:
                return operation(*args)
            except TransportError:
                if attempt == 2:
                    raise
                time.sleep(.2 * (attempt + 1))

    def _check_send_order(self, order_id, manual_reprint):
        if self.app.USE_SUPABASE:
            rows = (self.app.SUPABASE.table("orders").select("id,status,model_id,style_id,print_path")
                    .eq("id", order_id).limit(1).execute().data)
            if not rows:
                raise PrintError("ORDER_NOT_FOUND", "找不到列印訂單", 404)
            order = rows[0]
        else:
            order = self._order(order_id)
        self._assert_order_printable(order)
        if not manual_reprint:
            self._assert_style_configured(order)

    def send(self, job_id, key, manual_reprint=False):
        fingerprint = _payload_hash("send", job_id)
        replay = self._existing_operation(key, "send", job_id, fingerprint)
        if replay:
            return replay
        job = self.store.job(job_id)
        if not job:
            raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
        if (manual_reprint and self.store.revision_authorization(job_id)
                and os.environ.get("ORDER_PIXEL_REPRINT_ENABLED") != "true"):
            raise PrintError("REVISION_REPRINT_DISABLED", "修改版送印尚未啟用；可先保存與比較", 403)
        if not manual_reprint:
            if job.get("manual_independent"):
                raise PrintError("MANUAL_REPRINT_AUTH_REQUIRED", "獨立人工重印只能使用原操作識別送出", 403)
            self._assert_no_prior_physical_activity(job["order_id"])
        self._retry_send_db(self._check_send_order, job["order_id"], manual_reprint)
        if job["state"] == "UNKNOWN":
            raise PrintError("RECONCILE_REQUIRED", "前次送出結果不明，必須先查核，禁止直接重送")
        if job["state"] != "PREPARED":
            raise PrintError("BAD_PRINT_STATE", "目前任務狀態不可送到銳印")
        if not job.get("profile_complete"):
            raise PrintError("PROFILE_MISSING", "列印參數未設定，不可送到銳印")
        if not self.vendor_ready:
            raise PrintError("VENDOR_NOT_READY", "雲打印憑證、HTTPS public URL 或生產圖密鑰尚未完整設定", 503)
        # For operator-confirmed missing attempts, perform one more vendor
        # presence check just before the new vendor submission. An old task
        # can reappear after the operator's earlier check.
        older_confirmed = [] if manual_reprint else [
            attempt for attempt in self.store.jobs_for_order(job["order_id"])
            if int(attempt.get("attempt_no") or 0) < int(job.get("attempt_no") or 0)
            and attempt.get("ambiguous_operation") == "operator_confirmed_missing"
        ]
        if older_confirmed:
            self._assert_vendor_tasks_absent(older_confirmed)
        base = self._base_url()
        self._token_secret()
        owner, prior = self.store.claim_request(key, "send", job_id, fingerprint)
        if not owner:
            return self.store.job(job_id)
        nonce = secrets.token_urlsafe(18)
        expiry = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        claim = (self.store.claim_manual_reprint_send_if_safe if manual_reprint
                 else self.store.claim_send_if_safe)
        attempted_claim = False

        def acquire_claim():
            nonlocal attempted_claim
            # After a dropped RPC response, read back our unique nonce before
            # considering another PREPARED -> SENDING compare-and-set.
            if attempted_claim:
                current = self.store.job(job_id) or {}
                if current.get("state") == "SENDING" and current.get("artwork_token_nonce") == nonce:
                    return {"ok": True, "job": current}
            attempted_claim = True
            return claim(job_id, nonce=nonce, expires_at=expiry, device_id=self.client.device_id)

        decision = self._retry_send_db(acquire_claim)
        if not decision.get("ok"):
            code = str(decision.get("code") or "CONCURRENT_OPERATION")
            self.store.finish_request(key, "FAILED", {"job_id": job_id, "code": code})
            if code == "REPRINT_REQUIRED":
                raise PrintError("REPRINT_REQUIRED", "已有實體列印活動，禁止再次送出")
            if code == "JOB_NOT_FOUND":
                raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
            if code == "RECONCILE_REQUIRED":
                raise PrintError("RECONCILE_REQUIRED", "送出狀態不明或有延遲回報，必須先查核，禁止重送")
            if code == "STALE_PRINT_ATTEMPT":
                raise PrintError("STALE_PRINT_ATTEMPT", "這筆訂單已有較新的列印嘗試")
            if code == "MANUAL_REPRINT_AUTH_REQUIRED":
                raise PrintError("MANUAL_REPRINT_AUTH_REQUIRED", "此任務缺少店員人工重印授權", 403)
            raise PrintError("CONCURRENT_OPERATION", "另一個列印操作正在執行")
        claimed = decision["job"]
        try:
            self._retry_send_db(self._check_send_order, claimed["order_id"], manual_reprint)
        except PrintError:
            self.store.patch_job(job_id, {"state": "PREPARED", "last_error": "送出前訂單或生產設定已失效"}, ("SENDING",))
            self.store.finish_request(key, "FAILED", {"job_id": job_id, "code": "SEND_PREFLIGHT_FAILED"})
            raise
        token = self.artwork_token(claimed)
        file_url = f"{base}/api/print/artwork/{claimed['id']}/{token}"
        callback_url = f"{base}/api/print/callback"
        # The database claim above is the cross-process safety boundary. This
        # final read additionally avoids a vendor call when a callback acquired
        # the same order lock immediately after the claim and quarantined it.
        current = self._retry_send_db(self.store.job, job_id) or {}
        if current.get("state") != "SENDING" or current.get("artwork_token_nonce") != nonce:
            self.store.finish_request(key, "UNKNOWN", {
                "job_id": job_id, "code": "RECONCILE_REQUIRED"})
            raise PrintError("RECONCILE_REQUIRED", "舊列印活動已封鎖本次送出，請人工查核", 503)
        try:
            vendor_started = time.monotonic()
            result = self.client.receive_task(claimed, file_url, callback_url)
            vendor_ms = round((time.monotonic() - vendor_started) * 1000)
            if str(key).startswith("auto-send-") and vendor_ms >= 1000:
                self.app.app.logger.warning("print_auto_receive_timing order_ref=%s vendor_ms=%d",
                                            self._handoff_ref(claimed["order_id"]), vendor_ms)
            taskid = str((result or {}).get("taskid") or (result or {}).get("task_id") or "").strip()
            if not taskid:
                raise VendorAmbiguous("雲打印未回傳可確認的 taskid")
        except VendorAmbiguous as exc:
            job = self.store.patch_job(job_id, {"state": "UNKNOWN", "ambiguous_operation": "receiveTask", "last_error": str(exc)[:500]}, ("SENDING",))
            self.store.finish_request(key, "UNKNOWN", {"job_id": job_id, "code": "RECONCILE_REQUIRED"})
            raise PrintError("RECONCILE_REQUIRED", "送出結果不明，任務已鎖定；請按查核，不可重送", 503)
        except (VendorDisabled, VendorError) as exc:
            job = self.store.patch_job(job_id, {"state": "PREPARED", "last_error": str(exc)[:500]}, ("SENDING",))
            self.store.finish_request(key, "FAILED", {"job_id": job_id, "code": "VENDOR_REJECTED"})
            raise PrintError("VENDOR_REJECTED", str(exc), 502)
        except Exception as exc:
            self.app.app.logger.exception("Unexpected receiveTask failure for %s", job_id)
            job = self.store.patch_job(job_id, {"state": "UNKNOWN", "ambiguous_operation": "receiveTask", "last_error": "送出發生未預期中斷，必須先查核"}, ("SENDING",))
            self.store.finish_request(key, "UNKNOWN", {"job_id": job_id, "code": "RECONCILE_REQUIRED"})
            raise PrintError("RECONCILE_REQUIRED", "送出結果無法確認，任務已鎖定；請先查核", 503) from exc
        raw_status = str(result.get("status", "0"))
        job = self._retry_send_db(self.store.patch_job, job_id, {
            "state": CALLBACK_STATES.get(raw_status, "QUEUED"), "vendor_taskid": taskid,
            "vendor_raw_status": raw_status, "vendor_raw_message": str(result.get("msg") or "")[:500],
            "sent_at": utcnow(), "ambiguous_operation": None,
        }, ("SENDING",))
        if not job:
            current = self._retry_send_db(self.store.job, job_id) or {}
            if (str(current.get("vendor_taskid") or "") == taskid and current.get("sent_at")
                    and not current.get("ambiguous_operation") and current.get("state") != "UNKNOWN"):
                self._retry_send_db(self.store.finish_request, key, "COMPLETED",
                                    {"job_id": job_id, "vendor_taskid": taskid})
                return current
            if str(current.get("ambiguous_operation") or "") == "prior_attempt_activity":
                # The send claim won the database lock, but a superseded
                # physical callback quarantined this attempt while receiveTask
                # was in flight. Preserve the vendor audit without allowing the
                # send response to clear that sticky quarantine.
                self.store.patch_job(job_id, {
                    "vendor_taskid": taskid,
                    "vendor_raw_status": raw_status,
                    "vendor_raw_message": str(result.get("msg") or "")[:500],
                    "sent_at": utcnow(),
                })
                self.store.finish_request(key, "UNKNOWN", {
                    "job_id": job_id, "vendor_taskid": taskid,
                    "code": "RECONCILE_REQUIRED",
                })
                raise PrintError(
                    "RECONCILE_REQUIRED",
                    "舊列印活動已封鎖本次送出；雲端結果需人工查核",
                    503,
                )
            self.store.finish_request(key, "UNKNOWN", {
                "job_id": job_id, "vendor_taskid": taskid,
                "code": "RECONCILE_REQUIRED",
            })
            raise PrintError("RECONCILE_REQUIRED", "送出期間任務狀態改變，請人工查核", 503)
        self._retry_send_db(self.store.finish_request, key, "COMPLETED", {"job_id": job_id, "vendor_taskid": taskid})
        return job

    def start(self, job_id, key):
        # Kept as a fail-closed compatibility endpoint for old clients. A5
        # Desktop starts only after the operator confirms inside Ruiyin.
        raise PrintError(
            "DESKTOP_MANUAL_CONFIRMATION",
            "A5 桌面機請在銳印軟體人工確認；網站不會啟動實體打印",
            409,
        )

    def cancel(self, job_id, key):
        fingerprint = _payload_hash("cancel", job_id)
        replay = self._existing_operation(key, "cancel", job_id, fingerprint)
        if replay:
            return replay
        job = self.store.job(job_id)
        if not job:
            raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
        if job["state"] == "PREPARED":
            owner, _ = self.store.claim_request(key, "cancel", job_id, fingerprint)
            if not owner:
                return self.store.job(job_id)
            updated = self.store.patch_job(job_id, {"state": "CANCELED", "canceled_at": utcnow()}, ("PREPARED",))
            self.store.finish_request(key, "COMPLETED", {"job_id": job_id})
            return updated
        if job["state"] != "QUEUED":
            raise PrintError("BAD_PRINT_STATE", "只能取消尚未開始打印的等待任務")
        if not self.client.ready:
            raise PrintError("VENDOR_DISABLED", "雲打印未啟用或設備憑證未設定", 503)
        owner, _ = self.store.claim_request(key, "cancel", job_id, fingerprint)
        if not owner:
            return self.store.job(job_id)
        claimed = self.store.patch_job(job_id, {"state": "CANCELING", "last_error": None}, ("QUEUED",))
        if not claimed:
            self.store.finish_request(key, "FAILED", {"code": "CONCURRENT_OPERATION"})
            raise PrintError("CONCURRENT_OPERATION", "另一個列印操作正在執行")
        try:
            result = self.client.cancel_task(claimed["vendor_taskid"])
            if str((result or {}).get("status") or "") != "3":
                raise VendorAmbiguous("雲打印未回傳明確已取消狀態")
        except VendorAmbiguous as exc:
            updated = self.store.patch_job(job_id, {"state": "UNKNOWN", "ambiguous_operation": "cancelTask", "last_error": str(exc)[:500]}, ("CANCELING",))
            self.store.finish_request(key, "UNKNOWN", {"job_id": job_id, "code": "RECONCILE_REQUIRED"})
            raise PrintError("RECONCILE_REQUIRED", "取消結果不明，請先查核", 503)
        except (VendorDisabled, VendorError) as exc:
            updated = self.store.patch_job(job_id, {"state": "QUEUED", "last_error": str(exc)[:500]}, ("CANCELING",))
            self.store.finish_request(key, "FAILED", {"job_id": job_id, "code": "VENDOR_REJECTED"})
            raise PrintError("VENDOR_REJECTED", str(exc), 502)
        except Exception as exc:
            self.app.app.logger.exception("Unexpected cancelTask failure for %s", job_id)
            updated = self.store.patch_job(job_id, {"state": "UNKNOWN", "ambiguous_operation": "cancelTask", "last_error": "取消發生未預期中斷，必須先查核"}, ("CANCELING",))
            self.store.finish_request(key, "UNKNOWN", {"job_id": job_id, "code": "RECONCILE_REQUIRED"})
            raise PrintError("RECONCILE_REQUIRED", "取消結果無法確認，請先查核", 503) from exc
        updated = self.store.patch_job(job_id, {
            "state": "CANCELED", "canceled_at": utcnow(), "ambiguous_operation": None,
            "vendor_raw_status": str(result.get("status", "3")), "vendor_raw_message": str(result.get("msg") or "")[:500],
        }, ("CANCELING",))
        self.store.finish_request(key, "COMPLETED", {"job_id": job_id})
        return updated

    @staticmethod
    def _task_rows(value):
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            for name in ("list", "tasks", "rows", "data"):
                if name in value:
                    return PrintService._task_rows(value[name])
            return [value] if ("taskid" in value or "order_id" in value) else []
        return []

    def reconcile(self, job_id, key):
        fingerprint = _payload_hash("reconcile", job_id)
        replay = self._existing_operation(key, "reconcile", job_id, fingerprint)
        if replay:
            return replay
        job = self.store.job(job_id)
        if not job:
            raise PrintError("JOB_NOT_FOUND", "找不到列印任務", 404)
        if not self.client.ready:
            raise PrintError("VENDOR_DISABLED", "雲打印未啟用或設備憑證未設定", 503)
        owner, _ = self.store.claim_request(key, "reconcile", job_id, fingerprint)
        if not owner:
            return self.store.job(job_id)
        try:
            rows = self._task_rows(self.client.get_all_tasks())
        except (VendorAmbiguous, VendorDisabled, VendorError) as exc:
            self.store.finish_request(key, "FAILED", {"job_id": job_id, "code": "RECONCILE_FAILED"})
            raise PrintError("RECONCILE_FAILED", "目前無法完成雲端查核，任務維持原狀", 502) from exc
        match = None
        ambiguous = False
        taskid = str(job.get("vendor_taskid") or "")
        if taskid:
            candidates = [row for row in rows
                          if str(row.get("taskid") or row.get("task_id") or "") == taskid]
            match = candidates[0] if len(candidates) == 1 else None
            ambiguous = len(candidates) > 1
        else:
            identity = vendor_order_identity(job)
            candidates = [row for row in rows
                          if str(row.get("order_id") or "") == identity]
            if len(candidates) == 1:
                match = candidates[0]
            elif len(candidates) > 1:
                ambiguous = True
            elif not job.get("manual_independent"):
                # Independent manual jobs always use their attempt identity;
                # a legacy customer-order task cannot identify this new send.
                # Pre-attempt-identity tasks used the customer order id. They
                # are safe to adopt only when the remote candidate is unique.
                legacy = [row for row in rows
                          if str(row.get("order_id") or "") == job["order_id"]]
                match = legacy[0] if len(legacy) == 1 else None
                ambiguous = len(legacy) > 1
        status = ""
        taskid = ""
        message = ""
        if match:
            status = str(match.get("status", "0"))
            taskid = str(match.get("taskid") or match.get("task_id") or job.get("vendor_taskid") or "")
            message = str(match.get("msg") or "")[:500]
            owner = self.store.job_for_task(taskid) if taskid else None
            if owner and str(owner.get("id") or "") != str(job_id):
                match = None
                ambiguous = True
        result = self.store.apply_reconcile_safely(
            job_id,
            matched=bool(match),
            taskid=taskid,
            status=status,
            message=message,
            ambiguous=ambiguous,
        )
        updated = result["job"]
        if result.get("quarantined"):
            self.store.finish_request(key, "UNKNOWN", {
                "job_id": job_id, "found": bool(result.get("found")),
                "code": "RECONCILE_REQUIRED", "quarantined": True,
            })
            raise PrintError(
                "RECONCILE_REQUIRED",
                "舊列印嘗試曾回報實體活動；本次重推維持封鎖，請人工查核",
                503,
            )
        is_ambiguous = bool(result.get("ambiguous"))
        self.store.finish_request(key, "UNKNOWN" if is_ambiguous else "COMPLETED", {
            "job_id": job_id, "found": bool(result.get("found")),
            "ambiguous": is_ambiguous,
        })
        if is_ambiguous:
            raise PrintError("RECONCILE_REQUIRED", "查核結果有多筆候選，任務維持未知狀態，禁止重送", 503)
        if result.get("found"):
            self._sync_order(updated)
        return updated

    def _sync_order(self, job):
        independent = job.get("manual_independent")
        if independent and (not job["order_id"].startswith("MK-") or job.get("attempt_no") != 1):
            return
        target = "列印中" if job.get("state") == "PRINTING" else ("已完成" if job.get("state") == "COMPLETED" else "")
        if not target:
            return
        order = self.app.commerce.store.order(job["order_id"])
        if not order or order.get("status") == "作廢" or (independent and not order.get("remake_source_id")):
            return
        if target == "列印中" and order.get("status") == "已完成":
            return
        try:
            self.app.commerce.action(job["order_id"], "print_sync", target, key=f"print:{job['id']}:{target}")
        except Exception:
            self.app.app.logger.exception("Print callback order status sync failed for %s", job["id"])

    def task_callback(self, payload):
        if not self.client.valid_callback(payload):
            raise PrintError("INVALID_SIGNATURE", "簽名驗證失敗", 403)
        taskid = str(payload.get("taskid") or "").strip()
        if not taskid:
            raise PrintError("BAD_CALLBACK", "缺少 taskid", 400)
        job = self.store.job_for_task(taskid)
        if not job:
            raise PrintError("JOB_NOT_FOUND", "找不到對應列印任務", 404)
        status = str(payload.get("status") or "")
        msg = str(payload.get("msg") or "")[:500]
        # The vendor signature covers its auth tuple. Consume that tuple once so
        # a captured callback cannot be replayed with altered task/status fields.
        event_key = _hash(json.dumps(["task-auth", payload.get("device_id"), payload.get("once"), payload.get("time")], ensure_ascii=False, separators=(",", ":")))
        inserted = self.store.add_event("print_events", {
            "job_id": job["id"], "event_key": event_key, "event_type": "TASK_CALLBACK",
            "raw_status": status, "raw_message": msg, "payload_json": _safe_payload(payload),
        })
        if not inserted:
            existing = self.store.event("print_events", event_key) or {}
            original = existing.get("payload_json") or {}
            if (str(existing.get("job_id") or "") != job["id"] or
                    str(original.get("taskid") or "") != taskid or
                    str(existing.get("raw_status") or "") != status or
                    str(existing.get("raw_message") or "") != msg):
                raise PrintError("INVALID_REPLAY", "callback 驗證資料已被重用", 403)
        result = self.store.apply_task_callback(job["id"], status, msg)
        updated = result["job"]
        if not result.get("superseded"):
            self._sync_order(updated)
        return updated, not inserted

    def printer_callback(self, payload):
        if not self.client.valid_callback(payload):
            raise PrintError("INVALID_SIGNATURE", "簽名驗證失敗", 403)
        device = str(payload.get("device_id") or "")
        status = str(payload.get("status") or "")
        msg = str(payload.get("msg") or "")[:500]
        event_key = _hash(json.dumps(["printer-auth", device, payload.get("once"), payload.get("time")], ensure_ascii=False, separators=(",", ":")))
        inserted = self.store.add_event("printer_status_events", {
            "event_key": event_key, "device_id": device, "raw_status": status,
            "raw_message": msg, "payload_json": _safe_payload(payload),
        })
        if not inserted:
            existing = self.store.event("printer_status_events", event_key) or {}
            if str(existing.get("raw_status") or "") != status or str(existing.get("raw_message") or "") != msg:
                raise PrintError("INVALID_REPLAY", "printer callback 驗證資料已被重用", 403)
        return inserted

    def _manual_reprint_seed(self, order_id):
        """Build the first immutable print snapshot from the stored order image."""
        order = self._order(order_id)
        self._assert_order_printable(order)
        self._assert_style_configured(order)
        finance = self._finance(order_id)
        sku_id = str(finance.get("sku_id") or "")
        if not sku_id:
            binding = self.store.binding(order_id)
            sku_id = str((binding or {}).get("sku_id") or "")
        if not sku_id:
            raise PrintError("SKU_BINDING_REQUIRED", "舊訂單必須先明確補綁列印 SKU")
        profile = self._materialize_sku_profile(order, sku_id)
        if not profile:
            raise PrintError("PROFILE_MISSING", "請先到「品牌及型號」儲存此型號的列印參數")
        dispatch_profile = self._physical_film_profile(order, profile)
        if dispatch_profile is not profile:
            path, raw = self._canonical_artwork(order, profile)
        else:
            path = order["print_path"]
            raw = self._download_artwork(path)
        return order, {
            "sku_id": sku_id, "artwork_path": path,
            "artwork_sha256": hashlib.sha256(raw).hexdigest(),
            "artwork_token_nonce": secrets.token_urlsafe(18),
            "profile_complete": True,
            **{name: dispatch_profile.get(name) for name in (
                "width_mm", "height_mm", "left_mm", "top_mm", "copies",
                "spot_color", "channel", "angle")},
        }

    def manual_reprint(self, order_id, key, actor):
        """One operator action: authorize an attempt and submit it at most once."""
        if not self.vendor_ready:
            raise PrintError(
                "VENDOR_NOT_READY",
                "銳印尚未啟用或連線設定不完整，這次沒有建立或送出重印任務",
                503,
            )
        order = self._order(order_id)
        if order.get("remake_source_id"):
            raise PrintError("REVISION_REVIEW_REQUIRED", "重製訂單請由編輯器完成，或查核原派送紀錄")
        self._assert_order_printable(order)
        attempts = self.store.jobs_for_order(order_id)
        if attempts:
            seed = {"artwork_token_nonce": secrets.token_urlsafe(18)}
        else:
            order, seed = self._manual_reprint_seed(order_id)
        handoff = self.store.handoffs_for_orders([order_id]).get(str(order_id))
        review = bool(handoff and (
            handoff.get("state") == "REVIEW"
            or handoff.get("marker_version") == "legacy-auto-print-v1"))
        fingerprint = _payload_hash("manual_reprint", order_id)
        decision = self.store.authorize_manual_reprint(
            order_id, key, fingerprint, str(actor or "authenticated_admin")[:100],
            str(order.get("status") or ""), seed, handoff_review=review)
        if not decision.get("ok") or not isinstance(decision.get("job"), dict):
            code = str(decision.get("code") or "PRINT_UNAVAILABLE")
            messages = {
                "IDEMPOTENCY_CONFLICT": "同一操作識別已用於不同列印操作",
                "RECONCILE_REQUIRED": "前次任務正在傳送、結果不明或有延遲回報；必須先查核，禁止盲目重送",
                "ACTIVE_PRINT_JOB": "銳印已有待確認、列印中或取消中的任務，不能再建立重印",
                "PROFILE_MISSING": "原列印任務沒有完整生產圖或列印參數",
                "JOB_NOT_FOUND": "找不到已授權的重印任務",
                "REVISION_REVIEW_REQUIRED": "最新任務使用修改版設計；請回到訂單設計的 V1／V2 比較與確認，不可直接重新送任務",
            }
            status = 503 if code == "PRINT_UNAVAILABLE" else 409
            raise PrintError(code, messages.get(code, "人工重印目前無法送出"), status)
        job = decision["job"]
        # A deterministic child key ties vendor submission to the same button
        # operation. Replaying after a lost HTTP response returns the stored
        # job and never invokes receiveTask a second time.
        send_key = "manual-send-" + _hash(key)[:48]
        return self.send(str(job["id"]), send_key, manual_reprint=True)

    def check_order_resend(self, order_id):
        """Read-only vendor check; queue absence never clears uncertain history."""
        order = self._order(order_id)
        self._assert_order_printable(order)
        if order.get("status") in ("列印中", "已完成"):
            raise PrintError("REPRINT_REQUIRED", "訂單已列印中或已完成，不能直接重推，請人工查核")
        if not self.vendor_ready:
            raise PrintError("VENDOR_NOT_READY", "銳印尚未啟用或連線設定不完整，不能重新送任務", 503)
        try:
            remote = self._strict_vendor_task_rows(self.client.get_all_tasks())
        except (VendorAmbiguous, VendorDisabled, VendorError) as exc:
            raise PrintError("RECONCILE_FAILED", "銳印查核失敗，未重新送出；請稍後再試", 502) from exc
        if remote is None:
            raise PrintError("RECONCILE_FAILED", "銳印清單格式無法確認，禁止重新送出", 503)
        # Read again after the network request. Send still uses the existing
        # DB-atomic claim, including sticky physical evidence/quarantine checks.
        self._assert_no_prior_physical_activity(order_id)
        attempts = self.store.jobs_for_order(order_id)
        if any(j.get("vendor_taskid") for j in attempts):
            raise PrintError("VENDOR_TASK_STILL_EXISTS", "此訂單已有銳印 Task ID，不能直接重推；請到列印中心人工查核")
        identities = {order_id} | {vendor_order_identity(j) for j in attempts}
        if any(str(row.get("order_id") or "") in identities
               or re.fullmatch(re.escape(order_id) + r"-p\d+", str(row.get("order_id") or ""))
               for row in remote):
            raise PrintError("VENDOR_TASK_STILL_EXISTS", "銳印仍有此訂單的任務，禁止重複推送")
        latest = max(attempts, key=lambda j: int(j.get("attempt_no") or 0), default=None)
        if latest and (latest.get("ambiguous_operation") or latest["state"] not in ("PREPARED", "FAILED", "CANCELED")):
            raise PrintError("RECONCILE_REQUIRED", "任務仍在處理中或結果不明；待列印清單查無資料不代表從未列印，請人工查核")
        return {"action": "prepare" if not latest else ("send" if latest["state"] == "PREPARED" else "retry"),
                "job_id": latest["id"] if latest else None}

    def _revision_print_data(self, order_ids, jobs):
        from order_designs import Revisions

        versions = {}
        for row in Revisions(self.app).version_metadata(order_ids):
            output_sha = (row["pixel_sha"] if row["mode"] == "pixel-v1" else
                          row["layered_sha"] if row["layered_mode"] == "layered-v1" else None)
            public = {"version": row["version"], "saved_at": row["created_at"]}
            if output_sha:
                base = f"/api/admin/order-design/{row['order_id']}/revision/assets/{row['version']}"
                public.update(preview_url=f"{base}/outputPreview", production_url=f"{base}/outputPath")
            versions.setdefault(row["order_id"], {})[row["version"]] = (row["content_hash"], output_sha, public)
        audits = self.store.revision_authorizations([job["id"] for job in jobs if job.get("manual_independent")])
        job_versions = {}
        for job in jobs:
            audit = audits.get(job["id"])
            if not audit:
                continue
            version = audit.get("version")
            record = versions.get(job["order_id"], {}).get(version) if type(version) is int else None
            if record and record[0] == audit["versionHash"] and record[1] and record[1] == job.get("artwork_sha256"):
                job_versions[job["id"]] = version
        public_versions = {order_id: [record[2] for record in history.values()]
                           for order_id, history in versions.items()}
        return public_versions, job_versions

    @staticmethod
    def _order_card_job(job, versions):
        if not job:
            return None
        fields = ("id", "attempt_no", "state", "manual_independent", "vendor_taskid",
                  "vendor_raw_status", "created_at", "sent_at", "last_reconciled_at",
                  "reconcile_count", "ambiguous_operation", "started_at", "completed_at", "last_error")
        return {**{field: job.get(field) for field in fields},
                "profile_complete": bool(job.get("profile_complete")),
                "version": versions.get(job["id"]),
                "state_label": STATE_LABELS.get(job.get("state"), "未知")}

    def order_print_history(self, order_id):
        self._order(order_id)
        attempts = self.store.jobs_for_orders([order_id])
        versions, job_versions = self._revision_print_data([order_id], attempts)
        return {"versions": versions.get(order_id, []),
                "attempts": [self._order_card_job(job, job_versions) for job in attempts]}

    def recent_revision_order(self):
        seen = set()
        offset, limit = 0, 20
        while True:
            jobs = self.store.recent_revision_sends(offset, limit)
            for job in jobs:
                order_id = job["order_id"]
                if order_id not in seen and self.app.commerce.store.order(order_id):
                    return order_id
                seen.add(order_id)
            if len(jobs) < limit:
                return None
            offset += limit

    def order_summaries(self, order_ids):
        """Read-only batch overview for the order cards; no vendor requests."""
        ids = list(dict.fromkeys(str(value) for value in order_ids))
        attempts = self.store.jobs_for_orders(ids)
        versions, job_versions = self._revision_print_data(ids, attempts)
        latest = {}
        last_sent = {}
        physical = set()
        for job in attempts:
            order_id = str(job.get("order_id") or "")
            if self.store._physical_evidence(job):
                physical.add(order_id)
            prior = latest.get(order_id)
            if not prior or int(job.get("attempt_no") or 0) > int(prior.get("attempt_no") or 0):
                latest[order_id] = job
            sent = last_sent.get(order_id)
            observed = job.get("sent_at") or job.get("last_reconciled_at")
            if job.get("vendor_taskid") and observed and (not sent or observed > (sent.get("sent_at") or sent["last_reconciled_at"])):
                last_sent[order_id] = job
        result = {}
        for order_id in ids:
            revisions = [row for row in versions.get(order_id, []) if row["version"] > 1]
            result[order_id] = {
                "job": self._order_card_job(latest.get(order_id), job_versions),
                "last_sent": self._order_card_job(last_sent.get(order_id), job_versions),
                "latest_revision": revisions[0] if revisions else None,
                "latest_production": next((row for row in revisions if row.get("production_url")), None),
                "physical_activity": order_id in physical,
            }
        return {
            "jobs": result,
            "vendor_ready": bool(self.vendor_ready),
            "vendor_connected": bool(self.client.ready),
        }

    def dashboard(self, order_id=None, offset=0, limit=30):
        """Read only one page of orders. Avoid 200 image cards on first paint."""
        offset = max(0, int(offset))
        limit = max(1, min(50, int(limit)))
        if order_id:
            order = self.app.commerce.store.order(order_id)
            orders = [order] if order else []
            has_more = False
        elif self.app.USE_SUPABASE:
            fields = "id,customer_name,model_id,model_name,style_id,style_name,status,print_path,mockup_path,created_at_unix"
            fetched = (self.app.SUPABASE.table("orders").select(fields)
                       .order("created_at_unix", desc=True)
                       .range(offset, offset + limit).execute().data or [])
            has_more = len(fetched) > limit
            orders = fetched[:limit]
        else:
            fetched = self.app.commerce.store.local_orders()
            fetched.sort(key=lambda row: int(row.get("created_at_unix") or 0), reverse=True)
            orders = fetched[offset:offset + limit]
            has_more = len(fetched) > offset + limit
        commerce = self.app.commerce.read()
        finance = commerce.get("order_finance") or {}
        shop = self.app.cloud_get_json("shop_data", self.app.DATA_FILE, self.app.DEFAULT_SHOP_DATA)
        bindings = ({order_id: self.store.binding(order_id)} if order_id else
                    {row["order_id"]: row for row in self.store.bindings()})
        latest = {}
        physical = set()
        # Attempt number, never updated_at, determines which attempt is current.
        for job in self.store.jobs_for_orders(row["id"] for row in orders):
            order_key = str(job["order_id"])
            if self.store._physical_evidence(job):
                physical.add(order_key)
            current = latest.get(order_key)
            if (not current or int(job.get("attempt_no") or 0)
                    > int(current.get("attempt_no") or 0)):
                latest[order_key] = job
        profiles = {row["sku_id"]: row for row in self.store.profiles()}
        result = []
        for order in orders:
            order_id = order["id"]
            fin = finance.get(order_id) or {}
            finance_sku_id = str(fin.get("sku_id") or "")
            binding = bindings.get(order_id) or {}
            candidates = self._sku_candidates(order, commerce, shop) if not finance_sku_id else []
            candidate_ids = {row["id"] for row in candidates}
            binding_sku_id = str(binding.get("sku_id") or "")
            binding_valid = bool(binding_sku_id and binding_sku_id in candidate_ids)
            sku_id = finance_sku_id or (binding_sku_id if binding_valid else "")
            result.append({
                "order_id": order_id, "customer_name": order.get("customer_name") or "",
                "model": order.get("model_name") or "", "style": order.get("style_name") or "",
                "order_status": order.get("status") or "待處理", "time": order.get("created_at_unix"),
                "has_print": bool(order.get("print_path")), "sku_id": sku_id,
                "sku_source": "finance" if finance_sku_id else ("print_binding" if binding_valid else ""),
                "legacy_order": not bool(finance_sku_id),
                "binding_required": not finance_sku_id and not binding_valid,
                "sku_candidates": candidates,
                "suggested_sku_id": self._suggested_sku(order, candidates),
                "profile_available": bool(sku_id and sku_id in profiles),
                "profile": ({key: profiles[sku_id].get(key) for key in
                    ("width_mm", "height_mm", "left_mm", "top_mm", "copies", "spot_color", "channel", "angle")}
                    if sku_id in profiles else None),
                "preview_url": url_for("admin_order_file", order_id=order_id, kind="preview") if order.get("mockup_path") else "",
                "job": _public_job(latest.get(order_id)),
                "prior_physical_activity": order_id in physical,
            })
        handoffs = self.store.handoff_summary(include_order_ids=True)
        handoff_by_order = self.store.handoffs_for_orders(
            [row["order_id"] for row in result])
        for row in result:
            alert = handoff_by_order.get(str(row.get("order_id") or ""))
            if alert:
                row["handoff_alert"] = {
                    "state": alert.get("state"),
                    "error_code": alert.get("last_error_code"),
                    "marker_version": alert.get("marker_version"),
                }
        return {
            "rows": result,
            "next_offset": (offset + len(orders)) if has_more else None,
            "handoffs": handoffs,
            "vendor_ready": self.vendor_ready,
            "vendor_connected": self.client.ready,
            "vendor_enabled": self.client.enabled,
            "device_id": self.client.device_id if self.vendor_ready else "",
            "platform": A5_DESKTOP_METADATA,
        }


def install(app_module):
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    app = app_module.app
    service = PrintService(app_module)
    app_module.print_center = service

    # Commerce has committed finance/stock before this hook sees a success or
    # replay response. Any preparation failure is isolated from checkout.
    original_create_order = app.view_functions["create_order"]
    from functools import wraps

    @wraps(original_create_order)
    def create_order_with_auto_handoff(*args, **kwargs):
        response = app.make_response(original_create_order(*args, **kwargs))
        if response.status_code < 300:
            payload = response.get_json(silent=True)
            order_id = str((payload or {}).get("order_id") or "") if isinstance(payload, dict) else ""
            if order_id:
                # The durable outbox was committed with the order. Waking is
                # in-memory only and may be lost safely: the bounded periodic
                # worker will claim the DB row after restart. Checkout never
                # performs a second Supabase read or calls the vendor here.
                try:
                    service.wake_dispatcher()
                except Exception:
                    app.logger.exception(
                        "Post-commit print worker wake failed order_ref=%s",
                        service._handoff_ref(order_id))
        return response

    app.view_functions["create_order"] = create_order_with_auto_handoff

    @app.errorhandler(PrintError)
    def print_error(exc):
        payload = {"status": "error", "code": exc.code, "msg": str(exc)}
        if getattr(exc, "version", None):
            payload["version"] = exc.version
        return app_module.no_cache_json(payload, exc.status)

    @app.errorhandler(PrintConflict)
    def print_conflict(exc):
        return app_module.no_cache_json({"status": "error", "code": exc.code, "msg": str(exc)}, exc.status)

    def guarded(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return app_module.no_cache_json({"status": "error", "msg": "未登入"}, 401)
            try:
                return fn(*args, **kwargs)
            except (PrintError, PrintConflict):
                raise
            except Exception:
                app.logger.exception("Print Center operation failed")
                return app_module.no_cache_json({"status": "error", "code": "PRINT_UNAVAILABLE", "msg": "列印中心暫時無法完成操作"}, 503)
        return wrapped

    def body():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise PrintError("BAD_REQUEST", "列印操作格式錯誤", 400)
        return value

    def key(payload):
        value = str(request.headers.get("Idempotency-Key") or payload.get("idempotency_key") or "")
        if not KEY_RE.fullmatch(value):
            raise PrintError("IDEMPOTENCY_REQUIRED", "缺少有效的列印操作識別", 400)
        return value

    @app.route("/api/admin/print/handoffs")
    @guarded
    def print_handoffs():
        try:
            offset = max(0, int(request.args.get("offset", 0)))
        except ValueError:
            raise PrintError("BAD_REQUEST", "分頁格式錯誤", 400)
        return app_module.no_cache_json({"status": "success", "handoffs":
            service.store.handoff_summary(include_order_ids=True, offset=offset)})

    @app.route("/api/admin/print/jobs")
    @guarded
    def print_jobs():
        order_id = str(request.args.get('order_id') or '').strip()
        if order_id and not re.fullmatch(r'[A-Za-z0-9-]{1,100}', order_id):
            raise PrintError('BAD_REQUEST', '訂單編號格式錯誤', 400)
        try:
            offset = int(request.args.get('offset', '0'))
        except (ValueError, TypeError):
            raise PrintError('BAD_REQUEST', '分頁參數錯誤', 400)
        if offset < 0 or offset > 100000:
            raise PrintError('BAD_REQUEST', '分頁參數超出範圍', 400)
        from uploaded_reprint import enabled as upload_reprint_enabled
        return app_module.no_cache_json({"status": "success", "upload_reprint_enabled": upload_reprint_enabled(app_module),
                                        **service.dashboard(order_id or None, offset=offset)})

    @app.route("/api/admin/print/upload-reprint/check", methods=["POST"])
    @guarded
    def check_uploaded_reprint():
        from uploaded_reprint import handle
        return handle(app_module, service, send=False)

    @app.route("/api/admin/print/upload-reprint/send", methods=["POST"])
    @guarded
    def send_uploaded_reprint():
        from uploaded_reprint import handle
        return handle(app_module, service, send=True)

    @app.route("/api/admin/print/resend-check")
    @guarded
    def print_resend_check():
        order_id = str(request.args.get("order_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", order_id):
            raise PrintError("BAD_REQUEST", "訂單編號格式錯誤", 400)
        return app_module.no_cache_json({"status": "success", **service.check_order_resend(order_id)})

    @app.route("/api/admin/print/manual-reprint", methods=["POST"])
    @guarded
    def print_manual_reprint():
        payload = body()
        order_id = str(payload.get("order_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", order_id):
            raise PrintError("BAD_REQUEST", "訂單編號格式錯誤", 400)
        actor = (session.get("admin_user") or session.get("username")
                 or session.get("employee_name") or "authenticated_admin")
        job = service.manual_reprint(order_id, key(payload), str(actor))
        return app_module.no_cache_json({"status": "success", "job": _public_job(job)})

    @app.route("/api/admin/print/order-summaries")
    @guarded
    def print_order_summaries():
        raw = request.args.get("order_ids")
        if not raw or len(raw) > 21000:
            raise PrintError("BAD_REQUEST", "請提供最多 200 個訂單編號", 400)
        ids = raw.split(",")
        if len(ids) > 200 or any(
                not re.fullmatch(r"[A-Za-z0-9-]{1,100}", value) for value in ids):
            raise PrintError("BAD_REQUEST", "訂單編號格式錯誤或超過 200 個", 400)
        return app_module.no_cache_json({
            "status": "success", **service.order_summaries(ids)})

    @app.route("/api/admin/print/recent-revision-order")
    @guarded
    def print_recent_revision_order():
        return app_module.no_cache_json({
            "status": "success", "order_id": service.recent_revision_order()})

    @app.route("/api/admin/print/order-history/<order_id>")
    @guarded
    def print_order_history(order_id):
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", order_id):
            raise PrintError("BAD_REQUEST", "訂單編號格式錯誤", 400)
        return app_module.no_cache_json({"status": "success", **service.order_print_history(order_id)})

    @app.route("/api/admin/print/model-profiles", methods=["POST"])
    @guarded
    def print_model_profiles():
        result = service.save_model_profiles(body())
        return app_module.no_cache_json({"status": "success", **result})

    @app.route("/api/admin/print/binding", methods=["POST"])
    @guarded
    def print_binding():
        binding = service.save_binding(body())
        return app_module.no_cache_json({"status": "success", "binding": binding})

    @app.route("/api/admin/print/prepare", methods=["POST"])
    @guarded
    def print_prepare():
        payload = body()
        job = service.prepare(str(payload.get("order_id") or ""), key(payload))
        return app_module.no_cache_json({"status": "success", "job": _public_job(job)})

    @app.route("/api/admin/print/retry", methods=["POST"])
    @guarded
    def print_retry():
        payload = body()
        job = service.retry(str(payload.get("job_id") or ""), key(payload))
        return app_module.no_cache_json({"status": "success", "job": _public_job(job)})

    @app.route("/api/admin/print/manual-missing-retry", methods=["POST"])
    @guarded
    def print_manual_missing_retry():
        payload = body()
        actor = (session.get("admin_user") or session.get("username")
                 or session.get("employee_name") or "authenticated_admin")
        job = service.manual_retry_missing(
            str(payload.get("job_id") or ""), key(payload),
            str(payload.get("vendor_taskid") or ""),
            str(payload.get("operator_confirmation") or ""),
            str(actor),
        )
        return app_module.no_cache_json({"status": "success", "job": _public_job(job)})

    @app.route("/api/admin/print/profile-snapshot", methods=["POST"])
    @guarded
    def print_profile_snapshot():
        payload = body()
        job = service.snapshot_profile(str(payload.get("job_id") or ""), key(payload))
        return app_module.no_cache_json({"status": "success", "job": _public_job(job)})

    def operation(name):
        payload = body()
        job_id = str(payload.get("job_id") or "")
        result = getattr(service, name)(job_id, key(payload))
        return app_module.no_cache_json({"status": "success", "job": _public_job(result)})

    @app.route("/api/admin/print/send", methods=["POST"])
    @guarded
    def print_send():
        return operation("send")

    @app.route("/api/admin/print/start", methods=["POST"])
    @guarded
    def print_start():
        return operation("start")

    @app.route("/api/admin/print/cancel", methods=["POST"])
    @guarded
    def print_cancel():
        return operation("cancel")

    @app.route("/api/admin/print/reconcile", methods=["POST"])
    @guarded
    def print_reconcile():
        return operation("reconcile")

    @app.route("/api/print/artwork/<job_id>/<token>")
    def print_artwork(job_id, token):
        try:
            uuid.UUID(job_id)
        except (ValueError, AttributeError):
            return app_module.no_cache_json({"status": "error", "msg": "生產圖連結無效"}, 404)
        job = service.store.job(job_id)
        if not service.verify_artwork_token(job, token):
            return app_module.no_cache_json({"status": "error", "msg": "生產圖連結無效"}, 404)
        raw = service._download_artwork(job["artwork_path"])
        response = Response(raw, mimetype="image/png")
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.route("/api/print/callback", methods=["POST"])
    def print_callback():
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        if not isinstance(payload, dict):
            raise PrintError("BAD_CALLBACK", "callback 格式錯誤", 400)
        job, duplicate = service.task_callback(payload)
        return app_module.no_cache_json({"status": "success", "duplicate": duplicate, "job_id": job["id"]})

    @app.route("/api/print/printer-callback", methods=["POST"])
    def printer_callback():
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        if not isinstance(payload, dict):
            raise PrintError("BAD_CALLBACK", "callback 格式錯誤", 400)
        inserted = service.printer_callback(payload)
        return app_module.no_cache_json({"status": "success", "duplicate": not inserted})

    @app.after_request
    def inject_print_center(response):
        if request.path == "/admin" and response.status_code == 200 and response.mimetype == "text/html":
            response.direct_passthrough = False
            html = response.get_data(as_text=True)
            src = "/static/admin-print-center.js?v=20261210uploadreprint"
            if src not in html:
                response.set_data(html.replace("</body>", f'<link rel="stylesheet" href="/static/admin-print-center.css?v=20261019handoff3"><script src="{src}"></script></body>'))
            response.headers["Cache-Control"] = "no-store"
        return response


class AutoPrintDispatcher:
    """Recoverable receiveTask worker; it never starts physical printing."""
    def __init__(self, service, interval=5):
        self.service = service
        self.interval = interval
        self._event = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="print-auto-dispatch", daemon=True)

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()

    def wake(self):
        self._event.set()

    def _run(self):
        failures = 0
        delay = self.interval
        while True:
            self._event.wait(delay)
            self._event.clear()
            try:
                self.service.dispatch_auto_once()
                failures = 0
                delay = self.interval
            except Exception:
                failures += 1
                base = min(300, self.interval * (2 ** min(failures, 6)))
                delay = base + (int(time.monotonic() * 1000) % max(1, base // 4))
                self.service.app.app.logger.exception("Automatic print dispatcher cycle failed")


def start_auto_dispatcher(app_module):
    """Start after the Gunicorn worker is ready; tests drain explicitly."""
    global _AUTO_DISPATCHER
    if _AUTO_DISPATCHER is None:
        _AUTO_DISPATCHER = AutoPrintDispatcher(app_module.print_center)
        _AUTO_DISPATCHER.start()
    _AUTO_DISPATCHER.wake()
    return _AUTO_DISPATCHER
