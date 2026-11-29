"""Write some made-up sales to S3 as Parquet, for the example dashboard to read.

Usage: python seed.py s3://bucket/prefix/   (credentials and endpoint from the environment)
"""

import io
import random
import sys
from datetime import datetime, timedelta
from urllib.parse import urlparse

import boto3
import pandas as pd

uri = urlparse(sys.argv[1])
bucket, prefix = uri.netloc, uri.path.lstrip("/")
random.seed(7)
start = datetime(2026, 1, 1)
rows = [
    {
        "ordered_at": start + timedelta(minutes=random.randrange(90 * 24 * 60)),
        "region": random.choice(["EMEA", "EMEA", "AMER", "APAC"]),
        "product": random.choice(["anvil", "rocket", "magnet", "paint", "spring"]),
        "amount": round(random.lognormvariate(4, 0.8), 2),
    }
    for _ in range(5000)
]
buffer = io.BytesIO()
pd.DataFrame(rows).to_parquet(buffer, index=False)
s3 = boto3.client("s3")
if bucket not in [b["Name"] for b in s3.list_buckets()["Buckets"]]:
    s3.create_bucket(Bucket=bucket)
s3.put_object(Bucket=bucket, Key=f"{prefix}sales.parquet", Body=buffer.getvalue())
print(f"wrote {len(rows)} rows to s3://{bucket}/{prefix}sales.parquet")
