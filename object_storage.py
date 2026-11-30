"""Supabase and R2 object storage, separate from database persistence."""

import os
import re
from contextlib import closing
from functools import lru_cache
from urllib.parse import quote, unquote, urlsplit

from httpx import TransportError


ASSET_ROUTE = "/media/catalog/"


def uses_r2():
    return os.environ.get("FILE_STORAGE_BACKEND", "supabase").strip().lower() == "r2"


@lru_cache(maxsize=1)
def r2_client():
    import boto3
    from botocore.config import Config

    endpoint = os.environ.get("R2_S3_ENDPOINT", "").strip().rstrip("/")
    access = os.environ.get("R2_S3_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("R2_S3_SECRET_ACCESS_KEY", "").strip()
    if not re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", endpoint) or not access or not secret:
        raise RuntimeError("R2 storage configuration is incomplete")
    return boto3.client(
        "s3", endpoint_url=endpoint, region_name="auto",
        aws_access_key_id=access, aws_secret_access_key=secret,
        config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=20,
                      retries={"total_max_attempts": 1}, request_checksum_calculation="when_required",
                      response_checksum_validation="when_required", s3={"addressing_style": "path"}),
    )


def bucket(app, *, private):
    legacy_name = app.SUPABASE_PRIVATE_BUCKET if private else app.SUPABASE_PUBLIC_BUCKET
    if not uses_r2():
        return app.SUPABASE.storage.from_(legacy_name)
    name = os.environ.get("R2_PRIVATE_BUCKET" if private else "R2_PUBLIC_BUCKET", "").strip()
    other = os.environ.get("R2_PUBLIC_BUCKET" if private else "R2_PRIVATE_BUCKET", "").strip()
    if not name or not other or name == other:
        raise RuntimeError("R2 requires separate public-asset and private-order buckets")
    mirror = os.environ.get("R2_ROLLBACK_MIRROR", "").strip().lower() == "true"
    legacy = app.SUPABASE.storage.from_(legacy_name) if mirror else None
    return R2Bucket(r2_client(), name, legacy=legacy)


def _s3_status(exc):
    return getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")


class R2Bucket:
    def __init__(self, client, name, legacy=None):
        self.client = client
        self.name = name
        self.legacy = legacy

    def upload(self, path, data, file_options=None):
        from botocore.exceptions import ClientError

        if self.legacy is not None:
            try:
                self.legacy.upload(path, data, file_options=file_options)
            except Exception as exc:
                # An interrupted upload can already have created the immutable key.
                # Do not let an existing, different object pass the rollback gate.
                try:
                    stored = self.legacy.download(path)
                except Exception:
                    raise exc from None
                if stored != data:
                    raise exc
        try:
            self.client.put_object(Bucket=self.name, Key=path, Body=data,
                                   ContentType=(file_options or {}).get("content-type", "application/octet-stream"),
                                   IfNoneMatch="*")
        except ClientError as exc:
            if self.legacy is None or _s3_status(exc) != 412 or self.download(path) != data:
                raise

    def read(self, path):
        from botocore.exceptions import ClientError, ConnectionError, HTTPClientError

        try:
            obj = self.client.get_object(Bucket=self.name, Key=path)
            with closing(obj["Body"]) as body:
                return body.read(), obj.get("ContentType", "")
        except (ConnectionError, HTTPClientError) as exc:
            raise TransportError("R2 read transport failed") from exc
        except ClientError as exc:
            if self.legacy is None or _s3_status(exc) != 404:
                raise
            raw = self.legacy.download(path)
            # Supabase's download helper returns bytes. Detect MIME for the
            # same-origin public route using the existing image formats.
            from io import BytesIO
            from PIL import Image
            try:
                with Image.open(BytesIO(raw)) as image:
                    mime = Image.MIME.get(image.format, "")
            except OSError:
                mime = ""
            return raw, mime

    def download(self, path):
        return self.read(path)[0]

    def create_signed_url(self, path, expires):
        if self.legacy is not None:
            from botocore.exceptions import ClientError
            try:
                self.client.head_object(Bucket=self.name, Key=path)
            except ClientError as exc:
                if _s3_status(exc) != 404:
                    raise
                return self.legacy.create_signed_url(path, expires)
        url = self.client.generate_presigned_url("get_object", Params={"Bucket": self.name, "Key": path},
                                                 ExpiresIn=expires)
        return {"signedURL": url}

    def list(self, prefix, options=None):
        limit = int((options or {}).get("limit", 100))
        base = prefix.strip("/")
        base = f"{base}/" if base else ""
        result = self.client.list_objects_v2(Bucket=self.name, Prefix=base, Delimiter="/", MaxKeys=limit)
        names = [entry["Key"][len(base):] for entry in result.get("Contents", [])]
        names += [entry["Prefix"][len(base):].rstrip("/") for entry in result.get("CommonPrefixes", [])]
        return [{"name": name} for name in sorted(names) if name][:limit]

    def remove(self, paths):
        if not paths:
            return
        result = self.client.delete_objects(Bucket=self.name, Delete={"Objects": [{"Key": p} for p in paths]})
        if result.get("Errors"):
            raise RuntimeError("R2 could not delete one or more objects")


def valid_asset_key(path):
    return path and all(part not in ("", ".", "..") for part in path.split("/")) and (
        "\\" not in path and all(ord(char) >= 32 for char in path)
    )


def public_asset_key(origin, name, value):
    """Recognize app-local catalog URLs and original URLs for the public bucket."""
    if not isinstance(value, str) or not value.startswith(("/", "https://")):
        return None
    try:
        parsed = urlsplit(value)
        legacy = f"/storage/v1/object/public/{quote(name, safe='')}/"
        if not parsed.netloc and parsed.path.startswith(ASSET_ROUTE):
            path = unquote(parsed.path[len(ASSET_ROUTE):])
        elif (parsed.scheme == "https" and parsed.netloc == urlsplit(origin).netloc
              and parsed.path.startswith(legacy)):
            path = unquote(parsed.path[len(legacy):])
        else:
            return None
    except ValueError:
        return None
    return path if valid_asset_key(path) else None


def asset_url(key):
    return ASSET_ROUTE + quote(key, safe="/")


def rewrite_catalog_assets(origin, name, data):
    if isinstance(data, dict):
        return {k: rewrite_catalog_assets(origin, name, value) for k, value in data.items()}
    if isinstance(data, list):
        return [rewrite_catalog_assets(origin, name, value) for value in data]
    key = public_asset_key(origin, name, data)
    return asset_url(key) if key else data
