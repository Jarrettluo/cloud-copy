#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud-copy 存储抽象层：S3 兼容对象存储（本机 MinIO）。

2026-12-19：从华为云 OBS 切换为本机 MinIO，OBS 后端与凭据已彻底移除。

配置（.env / 环境变量）:
  S3_ENDPOINT        后端访问地址（如 http://127.0.0.1:9000）
  S3_PUBLIC_ENDPOINT 浏览器可达地址（如 https://<域名>:7010）；未设则回退 S3_ENDPOINT
  S3_ACCESS_KEY / S3_SECRET_KEY / S3_BUCKET / S3_REGION

统一接口（供 backend/main.py 使用）:
  Store.list(prefix, marker=None, max_keys=500) -> (items, truncated, next_marker)
  Store.put_bytes(key, data, ctype)
  Store.put_file(key, path, ctype)
  Store.head_bytes(key, max_bytes) -> (raw_bytes, truncated)   # 文本预览用
  Store.sign_put(key, ctype, expires) -> url                   # 直传/分片签名 URL
  Store.init_multipart(key, ctype) -> upload_id
  Store.sign_part(key, upload_id, part_no, ctype, expires) -> url
  Store.complete_multipart(key, upload_id, parts: [(num, etag)])
  Store.abort_multipart(key, upload_id)
  Store.sign_get(key, disposition, filename, ctype=None, expires=900) -> url
  Store.close()

所有失败抛 StorageError(message, status)；调用方转 HTTPException(status, message)。
"""
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

log = logging.getLogger("cloud-copy.store")


class StorageError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


@dataclass
class ObjectInfo:
    key: str
    size: int
    last_modified: datetime


def _parse_lm(v) -> datetime:
    """S3 返回 UTC datetime；统一转本地时区 datetime。兼容少量字符串形态。"""
    if isinstance(v, datetime):
        if v.tzinfo is not None:
            v = v.astimezone()  # UTC → 本地时区
        return v
    s = str(v or "")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d %H:%M:%S", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            return datetime.strptime(s, fmt)
        except (TypeError, ValueError):
            pass
    return datetime.now()


class Store:
    """S3 兼容对象存储（本机 MinIO）封装。"""

    def __init__(self) -> None:
        import boto3
        from botocore.client import Config

        _cfg = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=10,
            read_timeout=60,
            retries={"max_attempts": 3},
        )
        ak = os.environ.get("S3_ACCESS_KEY")
        sk = os.environ.get("S3_SECRET_KEY")
        if not ak or not sk:
            raise SystemExit("缺少 S3_ACCESS_KEY / S3_SECRET_KEY，请检查 .env")
        self.bucket = os.environ.get("S3_BUCKET") or "cloud-copy"
        self.label = os.environ.get("S3_LABEL") or "MinIO"
        self.backend = "s3"

        self._client = boto3.client(
            "s3",
            endpoint_url=os.environ.get("S3_ENDPOINT") or "http://127.0.0.1:9000",
            aws_access_key_id=ak,
            aws_secret_access_key=sk,
            region_name=os.environ.get("S3_REGION") or "us-east-1",
            config=_cfg,
        )

        # 签名 URL 对外端点：浏览器需要能直接访问（如 https://<域名>:7010）。
        # 未设置时回退到 S3_ENDPOINT（适用于后端与浏览器走同一地址的部署）。
        # 注意：Docker 内网部署（S3_ENDPOINT=http://minio:9000）时必设此项，
        # 否则浏览器拿到无法解析的 http://minio:9000 链接。
        public = (os.environ.get("S3_PUBLIC_ENDPOINT") or "").strip()
        if public and public != (os.environ.get("S3_ENDPOINT") or ""):
            self._presign_client = boto3.client(
                "s3",
                endpoint_url=public,
                aws_access_key_id=ak,
                aws_secret_access_key=sk,
                region_name=os.environ.get("S3_REGION") or "us-east-1",
                config=_cfg,
            )
        else:
            self._presign_client = self._client
        self._ensure_ready()

    # ---------------- 自动建桶 + CORS ----------------
    def _ensure_ready(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception:
            try:
                self._client.create_bucket(Bucket=self.bucket)
                log.info("s3 bucket %s created", self.bucket)
            except Exception as e:
                log.warning("s3 create bucket %s fail: %s（桶已存在且可写则忽略）", self.bucket, e)
        # MinIO 默认已按 Origin 回显 CORS（预检 204 + Allow-Methods），通常无需写入桶 CORS。
        # 仅当显式设置 S3_SETUP_CORS=1 时才写入；受限账号会 AccessDenied，属正常。
        if os.environ.get("S3_SETUP_CORS", "").lower() not in ("1", "true", "yes"):
            return
        try:
            self._client.put_bucket_cors(
                Bucket=self.bucket,
                CORSConfiguration={
                    "CORSRules": [{
                        "AllowedMethods": ["PUT", "GET", "HEAD"],
                        "AllowedOrigins": ["*"],
                        "AllowedHeaders": ["*"],
                        "ExposeHeaders": ["ETag"],
                        "MaxAgeSeconds": 3600,
                    }]
                },
            )
            log.info("s3 bucket cors written for %s", self.bucket)
        except Exception as e:
            log.warning("s3 set bucket cors skipped: %s（MinIO 默认 CORS 已可用）", e)

    # ---------------- 列表 ----------------
    def list(self, prefix: str, marker: str | None = None, max_keys: int = 500):
        kwargs = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": max_keys}
        if marker:
            kwargs["ContinuationToken"] = marker
        try:
            r = self._client.list_objects_v2(**kwargs)
        except Exception as e:
            raise StorageError(f"存储读取失败（{e}）")
        items = [ObjectInfo(o["Key"], o["Size"], _parse_lm(o.get("LastModified")))
                 for o in r.get("Contents", [])]
        truncated = bool(r.get("IsTruncated", False))
        next_marker = r.get("NextContinuationToken")
        return items, truncated, next_marker

    # ---------------- 写入 ----------------
    def put_bytes(self, key: str, data: bytes, ctype: str) -> None:
        try:
            self._client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=ctype)
        except Exception as e:
            raise StorageError(f"存储写入失败（{e}）")

    def put_file(self, key: str, path: str, ctype: str) -> None:
        try:
            self._client.upload_file(path, self.bucket, key, ExtraArgs={"ContentType": ctype})
        except Exception as e:
            raise StorageError(f"存储写入失败（{e}）")

    # ---------------- 文本预览：受限读取 ----------------
    def head_bytes(self, key: str, max_bytes: int):
        """读取对象前 max_bytes+1 字节；返回 (前 max_bytes 字节, 是否被截断)。"""
        try:
            g = self._client.get_object(Bucket=self.bucket, Key=key, Range=f"bytes=0-{max_bytes}")
        except Exception as e:
            code = str(getattr(e, "response", {}).get("Error", {}).get("Code", "") or "")
            status = 404 if code in ("NoSuchKey", "404") else 502
            raise StorageError("文件不存在" if status == 404 else f"存储读取失败（{code or e}）", status)
        try:
            raw = g["Body"].read(max_bytes + 1)
        finally:
            try:
                g["Body"].close()
            except Exception:
                pass
        truncated = len(raw) > max_bytes
        return raw[:max_bytes], truncated

    # ---------------- 签名 URL ----------------
    def sign_put(self, key: str, ctype: str, expires: int) -> str:
        try:
            return self._presign_client.generate_presigned_url(
                "put_object",
                Params={"Bucket": self.bucket, "Key": key, "ContentType": ctype},
                ExpiresIn=expires)
        except Exception as e:
            raise StorageError(f"签名失败（{e}）")

    def init_multipart(self, key: str, ctype: str) -> str:
        try:
            return self._client.create_multipart_upload(Bucket=self.bucket, Key=key, ContentType=ctype)["UploadId"]
        except Exception as e:
            raise StorageError(f"存储初始化失败（{e}）")

    def sign_part(self, key: str, upload_id: str, part_no: int, ctype: str, expires: int) -> str:
        try:
            return self._presign_client.generate_presigned_url(
                "upload_part",
                Params={"Bucket": self.bucket, "Key": key, "UploadId": upload_id, "PartNumber": part_no},
                ExpiresIn=expires)
        except Exception as e:
            raise StorageError(f"签名失败（{e}）")

    def complete_multipart(self, key: str, upload_id: str, parts) -> None:
        try:
            self._client.complete_multipart_upload(
                Bucket=self.bucket, Key=key, UploadId=upload_id,
                MultipartUpload={"Parts": [{"PartNumber": p[0], "ETag": p[1]} for p in parts]})
        except Exception as e:
            raise StorageError(f"合并分片失败（{e}）")

    def abort_multipart(self, key: str, upload_id: str) -> None:
        try:
            self._client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
        except Exception:
            pass

    def sign_get(self, key: str, disposition: str, filename: str, ctype: str | None = None,
                 expires: int = 900) -> str:
        """GET 签名 URL；可覆盖下载文件名与 Content-Type（S3 Response* 参数）。"""
        disp = f"{disposition}; filename*=UTF-8''{quote(filename)}"
        params = {"Bucket": self.bucket, "Key": key, "ResponseContentDisposition": disp}
        if ctype:
            params["ResponseContentType"] = ctype
        try:
            return self._presign_client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)
        except Exception as e:
            raise StorageError(f"签名失败（{e}）")

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
        if self._presign_client is not self._client:
            try:
                self._presign_client.close()
            except Exception:
                pass


def create_store() -> Store:
    return Store()