"""Offline upload reprint workflow. No accounts, database or real printer."""
import io
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from flask import Flask, jsonify, session
from PIL import Image, ImageDraw
from physical_film import EDGE, frame_for, pixels, profile_for_dispatch
from print_center import PrintError
from uploaded_reprint import handle, sha, verify_artwork


FRAME = frame_for(dict(print_w=61.5, print_h=37.5, print_x=71, print_y=30,
                       film_bleed_mm=.3, film_bleed_source=EDGE))
PROFILE = profile_for_dispatch(dict(width_mm=61.5,height_mm=37.5,left_mm=71,top_mm=30,angle=0), FRAME)


def encode(im, dpi=720):
    target = io.BytesIO()
    im.save(target, "PNG", dpi=(dpi,dpi))
    return target.getvalue()


def art():
    v1 = Image.new("RGBA", pixels(dict(FRAME, bleed=0)), (11,22,33,255))
    ImageDraw.Draw(v1).ellipse((30,30,61,61), fill=(0,0,0,0))
    v2 = Image.new("RGBA", pixels(FRAME), (11,22,33,255))
    v2.paste(v1,(9,9))
    return v1, v2


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.web = Flask(__name__)
        self.web.secret_key = "disposable upload reprint session"
        self.ctx = SimpleNamespace(app=self.web, POSTGRES_MODE=True, no_cache_json=lambda d,s=200:(jsonify(d),s))
        self.vendor = SimpleNamespace(vendor_ready=True, send=Mock(return_value=dict(
            id="fake-print-job", state="QUEUED", vendor_taskid="TEST-RECEIPT")))
        self.web.register_error_handler(PrintError,lambda e:(jsonify({"msg":str(e),"code":e.code}), e.status))
        def run(send):
            if not session.get("logged_in"):return ("unauthorized",401)
            return handle(self.ctx,self.vendor,send=="send")
        self.web.add_url_rule("/<send>",view_func=run,methods=("POST",))
        self.client = self.web.test_client()
        self.old,self.new = (encode(im) for im in art())
        self.source = {"id":"fixture-source","artwork_sha256":sha(self.old)}

    def login(self, client=None):
        with (client or self.client).session_transaction() as s:
            s["logged_in"]=True

    def call(self, endpoint, ticket="", raw=None, client=None, header=True):
        return (client or self.client).post("/"+endpoint,
            headers={"X-Upload-Reprint":"1"} if header else {},
            data={"order_id":"ORDER-1","artwork":(io.BytesIO(raw or self.new),"fixture.png"),"ticket":ticket})

    def test_geometry_original_holes_and_dpi(self):
        v1, v2 = art()
        self.assertEqual(verify_artwork(self.new,self.old,FRAME)["pixelSize"],[1760,1080])
        for point in ((10,10),(50,50)):
            altered=v2.copy();altered.putpixel(point,(255,0,0,255))
            with self.assertRaises(ValueError):
                verify_artwork(encode(altered),self.old,FRAME)
        with self.assertRaises(ValueError):
            verify_artwork(encode(v2,600),self.old,FRAME)
        with self.assertRaises(ValueError):
            verify_artwork(self.old,self.old,FRAME)

    @patch.dict("os.environ", {"ORDER_UPLOAD_REPRINT_ENABLED":"true"})
    def test_review_then_send_to_queue_without_start(self):
        order={"id":"ORDER-1"}
        with patch("uploaded_reprint.settings",return_value=(order,self.source,FRAME,PROFILE,self.old)), \
             patch("uploaded_reprint.prepare_job",side_effect=[
                 (dict(id="fake-print-job",state="PREPARED"),"fingerprint"),
                 (dict(id="fake-print-job",state="QUEUED",vendor_taskid="TEST-RECEIPT"),"fingerprint"),
             ]) as prepare:
            self.assertEqual(self.call("check").status_code,401)
            self.login(); self.assertEqual(self.call("check",header=False).status_code,403)
            preview=self.call("check")
            self.assertEqual(preview.status_code,200,preview.get_data())
            ticket=preview.json["ticket"]
            self.assertEqual(preview.json["profile"], PROFILE)
            prepare.assert_not_called()
            self.vendor.send.assert_not_called()
            foreign=self.web.test_client();self.login(foreign)
            self.assertEqual(self.call("send",ticket,client=foreign).status_code,409)
            alternate=art()[1];alternate.putpixel((0,0),(66,77,88,255))
            self.assertEqual(self.call("send",ticket,raw=encode(alternate)).status_code,409)
            prepare.assert_not_called()
            for _ in range(2):
                sent=self.call("send",ticket)
                self.assertEqual(sent.status_code,200,sent.get_data())
                self.assertEqual(sent.json["job"]["vendor_taskid"],"TEST-RECEIPT")
            self.vendor.send.assert_called_once_with("fake-print-job","upload-send-fingerprint",manual_reprint=True)

    @patch.dict("os.environ", {"ORDER_UPLOAD_REPRINT_ENABLED":"false"})
    def test_default_off(self):
        self.login()
        self.assertEqual(self.call("check").status_code,403)
        self.vendor.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
