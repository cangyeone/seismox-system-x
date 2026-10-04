"""Local immutable objects and optional S3-compatible objects behind one contract."""

import hashlib
import os
from pathlib import Path, PurePosixPath
import tempfile
from functools import lru_cache
from ..config import settings

MAX_OBJECT_BYTES = 128 * 1024 * 1024


def key_for(data):
    if len(data) > MAX_OBJECT_BYTES:
        raise ValueError("Evidence object exceeds 128 MiB; split the input")
    digest = hashlib.sha256(data).hexdigest()
    return f"sha256/{digest[:2]}/{digest}"


def validate_key(key):
    parts = PurePosixPath(key).parts
    if (
        len(parts) != 3
        or parts[0] != "sha256"
        or len(parts[2]) != 64
        or parts[1] != parts[2][:2]
        or any(c not in "0123456789abcdef" for c in parts[2])
    ):
        raise ValueError("Invalid content-addressed object key")
    if key != "/".join(parts):
        raise ValueError("Noncanonical object key")
    return key


def verified(key, data):
    validate_key(key)
    if key_for(data) != key:
        raise ValueError("Evidence object checksum mismatch")
    return data


class LocalObjectStore:
    shared = False

    def __init__(self, root):
        self.root = Path(root).resolve()

    def path(self, key):
        path = (self.root / validate_key(key)).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Object path escaped storage root")
        return path

    def put(self, data):
        key = key_for(data)
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            self.read(key)
            return key
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            tmp = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        try:
            try:
                os.link(
                    tmp, path
                )  # An immutable object is never replaced by another writer.
            except FileExistsError:
                self.read(key)
            for directory in (path.parent, path.parent.parent, self.root):
                fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)
        return key

    def read(self, key):
        path = self.path(key)
        if path.stat().st_size > MAX_OBJECT_BYTES:
            raise ValueError("Stored evidence exceeds size limit")
        return verified(key, path.read_bytes())


class S3ObjectStore:
    shared = True

    def __init__(self, client, bucket):
        if not bucket:
            raise ValueError("S3 object bucket is required")
        self.client, self.bucket = client, bucket

    def put(self, data):
        import base64

        key = key_for(data)
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                IfNoneMatch="*",
                ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode(),
            )
        except Exception as exc:
            if getattr(exc, "response", {}).get("ResponseMetadata", {}).get(
                "HTTPStatusCode"
            ) not in (409, 412):
                raise
            # Conditional-write conflicts are safe only if the existing bytes agree.
            self.read(key)
        return key

    def read(self, key):
        response = self.client.get_object(Bucket=self.bucket, Key=validate_key(key))
        body = response["Body"]
        try:
            if response["ContentLength"] > MAX_OBJECT_BYTES:
                raise ValueError("Stored evidence exceeds size limit")
            data = body.read(MAX_OBJECT_BYTES + 1)
            if len(data) != response["ContentLength"]:
                raise ValueError("Object transfer truncated")
            return verified(key, data)
        finally:
            body.close()


def object_store():
    if settings.object_backend == "local":
        return LocalObjectStore(settings.object_root or settings.data_dir / "objects")
    return _s3_store(
        settings.object_endpoint, settings.object_region, settings.object_bucket
    )


@lru_cache(maxsize=4)
def _s3_store(endpoint, region, bucket):
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        raise RuntimeError(
            "Install requirements-objectstore.txt to enable S3"
        ) from None
    # Explicit environment credentials take precedence; dotenv values
    # are limited to explicit AWS credentials, never arbitrary process settings.
    from dotenv import dotenv_values

    local = dotenv_values(settings.model_config["env_file"])
    credentials = {}
    source = (
        os.environ
        if any(
            os.environ.get(k)
            for k in (
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_PROFILE",
            )
        )
        else local
    )
    for variable, argument in [
        ("AWS_ACCESS_KEY_ID", "aws_access_key_id"),
        ("AWS_SECRET_ACCESS_KEY", "aws_secret_access_key"),
        ("AWS_SESSION_TOKEN", "aws_session_token"),
    ]:
        value = source.get(variable)
        if value:
            credentials[argument] = value
    client = boto3.client(
        "s3",
        **credentials,
        endpoint_url=endpoint or None,
        region_name=region,
        config=Config(
            connect_timeout=3,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
            s3={"addressing_style": "path"},
        ),
    )
    return S3ObjectStore(client, bucket)
