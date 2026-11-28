"""Example dashboard: a Streamlit app over Parquet files in S3.

It is an ordinary Streamlit app. dashyard runs the image as it is, hands it the settings
from dashboard.yaml as environment variables (DATA_URI and REGION_FILTER here) and AWS
credentials that can read the dashboard's declared data locations and nothing else.
"""

import io
import os
from urllib.parse import urlparse

import boto3
import pandas as pd
import streamlit as st


@st.cache_data(ttl=60)
def load() -> pd.DataFrame:
    uri = urlparse(os.environ["DATA_URI"])
    bucket, prefix = uri.netloc, uri.path.lstrip("/")
    s3 = boto3.client("s3")  # credentials (and, locally, the endpoint) come from the environment
    frames = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(".parquet"):
                body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
                frames.append(pd.read_parquet(io.BytesIO(body)))
    return pd.concat(frames) if frames else pd.DataFrame()


st.set_page_config(page_title="Sales", layout="wide")
st.title("Sales")
df = load()
if df.empty:
    st.info(f"No Parquet files under {os.environ['DATA_URI']} yet.")
    st.stop()

region = os.environ.get("REGION_FILTER")
if region:
    df = df[df["region"] == region]
    st.caption(f"Region: {region}")

products = sorted(df["product"].unique())
chosen = st.multiselect("Products", products, default=products)
df = df[df["product"].isin(chosen)]

left, middle, right = st.columns(3)
left.metric("Orders", f"{len(df):,}")
middle.metric("Revenue", f"{df['amount'].sum():,.0f}")
right.metric("Average order", f"{df['amount'].mean():,.2f}" if len(df) else "-")

st.subheader("Daily revenue")
st.line_chart(df.set_index("ordered_at")["amount"].resample("D").sum(), y_label="amount")

st.subheader("Revenue by product")
st.bar_chart(df.groupby("product")["amount"].sum(), y_label="amount")

st.subheader("Largest orders")
st.dataframe(df.nlargest(20, "amount"), hide_index=True, use_container_width=True)
