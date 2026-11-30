import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from botocore.exceptions import ClientError

import app
from editable_stickers import public_image
from object_storage import R2Bucket, bucket, rewrite_catalog_assets


class ObjectStorageTest(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.client = Mock()
        self.module = SimpleNamespace(
            SUPABASE=self.db, SUPABASE_URL="https://example.supabase.co",
            SUPABASE_PUBLIC_BUCKET="case-assets", SUPABASE_PRIVATE_BUCKET="case-private",
        )
        self.r2 = {
            "FILE_STORAGE_BACKEND": "r2",
            "R2_PUBLIC_BUCKET": "catalog-assets",
            "R2_PRIVATE_BUCKET": "customer-orders",
        }
        png = io.BytesIO()
        Image.new("RGBA", (9, 13), (20, 40, 60, 127)).save(png, "PNG", dpi=(720, 720))
        self.png = png.getvalue()

    def test_default_uses_existing_storage_without_r2_credentials(self):
        with patch.dict(os.environ, {"FILE_STORAGE_BACKEND": "supabase"}):
            self.assertIs(bucket(self.module, private=True), self.db.storage.from_.return_value)
        self.db.storage.from_.assert_called_once_with("case-private")

    def test_private_upload_is_create_only_and_keeps_original_object_key(self):
        with patch.dict(os.environ, self.r2), patch("object_storage.r2_client", return_value=self.client):
            private = bucket(self.module, private=True)
            private.upload("orders/test/print.png", self.png, {"content-type": "image/png"})
        self.client.put_object.assert_called_once_with(
            Bucket="customer-orders", Key="orders/test/print.png", Body=self.png,
            ContentType="image/png", IfNoneMatch="*",
        )
        self.db.storage.from_.assert_not_called()

    def test_catalog_rewrite_preserves_versioned_legacy_references_and_other_urls(self):
        legacy = "https://example.supabase.co/storage/v1/object/public/case-assets/templates/%E8%B2%93.png"
        private = "https://example.supabase.co/storage/v1/object/authenticated/case-private/print.png"
        external = legacy.replace("example.supabase.co", "unrelated.supabase.co")
        values = [legacy, private, external, "/media/catalog/%2E%2E/orders/private.png", "一個名字"]
        converted = rewrite_catalog_assets(self.module.SUPABASE_URL, "case-assets", values)
        self.assertEqual(converted, ["/media/catalog/templates/%E8%B2%93.png", *values[1:]])

    def test_editor_and_public_route_read_catalog_bucket_only(self):
        self.client.get_object.side_effect = lambda **_: {"Body": io.BytesIO(self.png), "ContentType": "image/png"}
        with (
            patch.dict(os.environ, self.r2),
            patch("object_storage.r2_client", return_value=self.client),
            patch.object(app, "USE_SUPABASE", True),
        ):
            web = app.app.test_client()
            response = web.get("/media/catalog/templates/safe.png")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, self.png)
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(web.get("/media/catalog/%2E%2E/orders/print.png").status_code, 404)
            self.assertEqual(web.get("/api/admin/order_file/fixture/print").status_code, 401)
            self.assertEqual(public_image(self.module, "/media/catalog/templates/safe.png"), self.png)
        self.assertEqual([c.kwargs for c in self.client.get_object.call_args_list], [
            {"Bucket": "catalog-assets", "Key": "templates/safe.png"},
            {"Bucket": "catalog-assets", "Key": "templates/safe.png"},
        ])

    def test_r2_janitor_keeps_folder_and_file_names_in_existing_shape(self):
        self.client.list_objects_v2.return_value = {
            "CommonPrefixes": [{"Prefix": "design-temp/100/"}],
            "Contents": [{"Key": "design-temp/foo.png"}],
        }
        self.assertEqual(R2Bucket(self.client, "customer-orders").list("design-temp", {"limit": 20}),
                         [{"name": "100"}, {"name": "foo.png"}])
        self.client.list_objects_v2.assert_called_once_with(
            Bucket="customer-orders", Prefix="design-temp/", Delimiter="/", MaxKeys=20,
        )

    def test_rollout_mirrors_writes_without_deleting_supabase_originals(self):
        legacy = Mock()
        store = R2Bucket(self.client, "customer-orders", legacy=legacy)
        options = {"content-type": "image/png"}
        store.upload("orders/test/print.png", self.png, options)
        legacy.upload.assert_called_once_with("orders/test/print.png", self.png, file_options=options)
        self.client.put_object.assert_called_once()
        self.client.delete_objects.return_value = {}
        store.remove(["orders/test/print.png"])
        legacy.remove.assert_not_called()
        self.client.delete_objects.assert_called_once()

    def test_rollout_falls_back_only_for_a_missing_r2_object(self):
        legacy = Mock()
        legacy.download.return_value = self.png
        store = R2Bucket(self.client, "customer-orders", legacy=legacy)
        def error(status):
            return ClientError({"ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")
        self.client.get_object.side_effect = error(404)
        self.assertEqual(store.read("orders/test/print.png"), (self.png, "image/png"))
        self.client.head_object.side_effect = error(404)
        self.assertIs(store.create_signed_url("orders/test/preview.png", 300),
                      legacy.create_signed_url.return_value)
        legacy.download.reset_mock()
        self.client.get_object.side_effect = error(403)
        with self.assertRaises(ClientError):
            store.download("orders/test/print.png")
        legacy.download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
