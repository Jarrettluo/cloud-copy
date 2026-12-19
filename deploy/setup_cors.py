#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置 MinIO / S3 桶 CORS（浏览器直传需要）。

用法: python3 deploy/setup_cors.py
说明: allowedOrigin 允许全部来源（签名 URL 本身即凭证，有效期内可用）；
      allowedMethod 需含 PUT（直传）与 GET/HEAD（下载）；
      exposeHeader 需含 ETag（分片上传合并时回传）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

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
c.put_bucket_cors(
    Bucket=B,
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
print("setBucketCors: OK")
print(c.get_bucket_cors(Bucket=B))