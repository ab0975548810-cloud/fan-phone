"""Copy and verify Supabase Storage objects without changing the source.

Configuration is read from the environment. The default only lists the source.
Run with --copy after checking the inventory and destination access.
"""

import argparse
import hashlib
import json
import os
import re
from contextlib import closing
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


BUCKETS = {
    "case-assets": "fanphone-assets",
    "case-private": "fanphone-orders-private",
}
OBJECT_HEADERS = ("ContentType", "CacheControl", "ContentDisposition",
                  "ContentEncoding", "ContentLanguage", "Expires")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SupabaseStorage:
    """Read-only source using the site's existing Storage credentials."""

    def __init__(self, project_url, key):
        if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co", project_url):
            raise ValueError("Invalid Supabase origin")
        self.base = project_url + "/storage/v1"
        self.headers = {"apikey": key, "Accept-Encoding": "identity"}
        if not key.startswith("sb_secret_"):
            self.headers["Authorization"] = "Bearer " + key
        self.opener = build_opener(NoRedirect())

    def _open(self, path, data=None):
        headers = self.headers.copy()
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        return self.opener.open(Request(self.base + path, data=data, headers=headers), timeout=30)

    def list_objects(self, bucket):
        folders = [""]
        while folders:
            prefix = folders.pop()
            offset = 0
            while True:
                with self._open(f"/object/list/{bucket}", {
                    "prefix": prefix, "limit": 100, "offset": offset,
                    "sortBy": {"column": "name", "order": "asc"},
                }) as response:
                    rows = json.load(response)
                if not isinstance(rows, list):
                    raise ValueError("Unexpected Storage list response")
                for row in rows:
                    key = "/".join(filter(None, (prefix, row["name"])))
                    if row.get("id") is None and row.get("metadata") is None:
                        folders.append(key)
                    else:
                        metadata = row.get("metadata") or {}
                        yield {"Key": key, "Size": int(metadata["size"]),
                               "ETag": metadata.get("eTag")}
                if len(rows) < 100:
                    break
                offset += len(rows)

    def get_object(self, *, Bucket, Key):
        path = quote(Key, safe="/")
        response = self._open(f"/object/authenticated/{Bucket}/{path}")
        obj = {"Body": response, "ContentLength": int(response.headers["Content-Length"])}
        for header in ("Content-Type", "Cache-Control", "Content-Encoding", "Content-Language"):
            value = response.headers.get(header)
            if value:
                obj[header.replace("-", "")] = value
        return obj


def s3_client(provider):
    import boto3
    from botocore.config import Config

    endpoint = os.environ[f"{provider}_S3_ENDPOINT"].rstrip("/")
    if provider == "R2":
        pattern = r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com"
        region = "auto"
    else:
        pattern = r"https://[a-z0-9]+\.(?:storage\.)?supabase\.co/storage/v1/s3"
        region = os.environ["SUPABASE_S3_REGION"]
    if not re.fullmatch(pattern, endpoint):
        raise ValueError(f"Invalid {provider} S3 endpoint")
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=os.environ[f"{provider}_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ[f"{provider}_S3_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4", request_checksum_calculation="when_required",
                      response_checksum_validation="when_required", s3={"addressing_style": "path"}),
    )


def source_objects(client, bucket):
    if isinstance(client, SupabaseStorage):
        yield from client.list_objects(bucket)
        return
    pager = client.get_paginator("list_objects_v2")
    for page in pager.paginate(Bucket=bucket):
        yield from page.get("Contents", ())


def read_object(client, bucket, key):
    obj = client.get_object(Bucket=bucket, Key=key)
    with closing(obj["Body"]) as stream:
        raw = stream.read()
    if len(raw) != obj["ContentLength"]:
        raise ValueError("Downloaded byte count did not match the object header")
    headers = {name: obj[name] for name in OBJECT_HEADERS if obj.get(name) is not None}
    return raw, headers


def copy_one(source, target, source_bucket, target_bucket, entry):
    from botocore.exceptions import ClientError

    key = entry["Key"]
    raw, headers = read_object(source, source_bucket, key)
    if len(raw) != entry["Size"]:
        raise ValueError("Source size changed during the copy")
    digest = hashlib.sha256(raw).digest()
    try:
        target.put_object(Bucket=target_bucket, Key=key, Body=raw,
                          IfNoneMatch="*", **headers)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise
    saved, saved_headers = read_object(target, target_bucket, key)
    if len(saved) != len(raw) or hashlib.sha256(saved).digest() != digest:
        raise ValueError("R2 content differs from the source")
    if any(saved_headers.get(name) != value for name, value in headers.items()):
        raise ValueError("R2 object headers differ from the source")
    return len(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy", action="store_true", help="Copy and re-read all destination objects")
    args = parser.parse_args()
    try:
        source = s3_client("SUPABASE")
        target = s3_client("R2") if args.copy else None
        for source_bucket, target_bucket in BUCKETS.items():
            count = byte_count = 0
            for entry in source_objects(source, source_bucket):
                byte_count += (copy_one(source, target, source_bucket, target_bucket, entry)
                               if target else entry["Size"])
                count += 1
            print(f"{source_bucket}: {count} objects, {byte_count} bytes "
                  f"{'verified in R2' if target else 'listed'}")
    except Exception as exc:
        # SDK errors can contain private object paths, URLs or credentials.
        metadata = getattr(exc, "response", {}).get("ResponseMetadata", {})
        status = metadata.get("HTTPStatusCode")
        parser.exit(1, f"Storage operation stopped: {type(exc).__name__}"
                       f"{f' (HTTP {status})' if isinstance(status, int) else ''}.\n")


if __name__ == "__main__":
    main()
