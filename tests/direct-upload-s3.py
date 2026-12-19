#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MinIO/S3 直传路径回归：single / multipart / abort（存储抽象层重构后验证）。测完自动清理。"""
import random
import string
import sys

import requests

BASE = "http://127.0.0.1/cloud-copy/api"
S = requests.Session()
fails = []


def check(n, c, e=""):
    print(("  ✓ " if c else "  ✗ ") + n + (("  | " + str(e)) if e else ""))
    if not c:
        fails.append(n)


CODE = "".join(random.choices(string.ascii_uppercase, k=6))
print(f"== S3 direct-upload regression (code {CODE}) ==")

# 1) single：≤64MB 单 PUT 签名
body = b"hello signed single\n"
r = S.post(BASE + "/upload_init", json={"code": CODE, "filename": "signed-single.txt", "size": len(body)})
d = r.json()
check("init single", r.ok and d.get("mode") == "single", d.get("mode"))
put = requests.put(d["url"], data=body, headers={"Content-Type": d["ctype"]})
check("PUT single 2xx", put.status_code in (200, 201), put.status_code)
r = S.post(BASE + "/upload_complete", json={"code": CODE, "key": d["key"], "size": len(body)})
check("complete single", r.ok and r.json().get("ok"),
      (r.json().get("item", {}).get("name") if r.ok else r.text[:100]))

# 2) multipart：init 80MB → 按后端给出的 partSize 真实分片上传后合并
#    注意：S3/MinIO 要求除最后一片外每片 ≥5MB（OBS 无此限制）——
#    早前版本只传 1MB/片，切到 MinIO 后会报 EntityTooSmall。
SIZE = 80 * 1024 * 1024
r = S.post(BASE + "/upload_init", json={"code": CODE, "filename": "signed-multi.bin", "size": SIZE})
d = r.json()
count = d.get("count")
check("init multipart", r.ok and d.get("mode") == "multipart", f"parts={count} partSize={d.get('partSize')}")
assert d.get("partSize", 0) >= 5 * 1024 * 1024, "partSize 必须 ≥5MB"
payload = b"\x5a" * SIZE
etags = []
for i in range(count):
    st = i * d["partSize"]
    en = min(SIZE, st + d["partSize"])
    p2 = requests.put(d["parts"][i], data=payload[st:en], headers={"Content-Type": d["ctype"]})
    etags.append(p2.headers.get("ETag", "").strip('"'))
    check(f"PUT part{i + 1}/{count} ({(en - st) // 1048576}MB)", p2.status_code in (200, 201), p2.status_code)
r = S.post(BASE + "/upload_complete", json={
    "code": CODE, "key": d["key"], "size": SIZE, "uploadId": d["uploadId"],
    "parts": [{"partNum": i + 1, "etag": etags[i]} for i in range(count)],
})
check("complete multipart", r.ok and r.json().get("ok"),
      (r.json().get("item", {}).get("size") if r.ok else r.text[:150]))
check("合并后大小一致", r.ok and r.json().get("item", {}).get("size") == SIZE,
      (r.json().get("item", {}).get("size") if r.ok else None))

# 3) abort：init 后放弃
r = S.post(BASE + "/upload_init", json={"code": CODE, "filename": "signed-abort.bin", "size": 80 * 1024 * 1024})
d2 = r.json()
r = S.post(BASE + "/upload_abort", json={"code": CODE, "key": d2["key"], "uploadId": d2["uploadId"]})
check("abort 2xx", r.ok and r.json().get("ok"))

# 4) 列表含两个产物
r = S.get(BASE + "/list/" + CODE)
names = [i["name"] for i in r.json().get("items", [])]
check("list=single+multi", "signed-single.txt" in names and "signed-multi.bin" in names, names)

# 5) 清理（安全阀：只删 signed- 前缀对象）
try:
    import os
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, BASE_DIR)
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
    import boto3
    from botocore.client import Config
    c = boto3.client(
        "s3",
        endpoint_url=os.environ.get("S3_ENDPOINT", "http://127.0.0.1:9000"),
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name=os.environ.get("S3_REGION", "us-east-1"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    B = os.environ["S3_BUCKET"]
    pref = os.environ.get("STORAGE_PREFIX", "cloud-copy") + f"/{CODE}/"
    rr = c.list_objects_v2(Bucket=B, Prefix=pref, MaxKeys=100)
    n = 0
    for o in rr.get("Contents", []):
        assert "signed-" in o["Key"], "safety valve: refusing to delete " + o["Key"]
        c.delete_object(Bucket=B, Key=o["Key"])
        n += 1
    print(f"  · cleaned {n} test objects")
except Exception as e:
    print("  ! cleanup skip:", e)

print()
print("FAILS:", fails if fails else "none — ALL PASS ✓")
sys.exit(1 if fails else 0)
