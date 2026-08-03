# create_bucket.py
import os
import boto3
from botocore.client import Config
from botocore.exceptions import ClientError
from dotenv import load_dotenv

load_dotenv()

REGION = os.environ.get("DO_REGION", "nyc3")
BUCKET_NAME = os.environ["DO_BUCKET_NAME"]

client = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://{REGION}.digitaloceanspaces.com",
    aws_access_key_id=os.environ["SPACES_ACCESS_KEY"],
    aws_secret_access_key=os.environ["SPACES_SECRET_KEY"],
    config=Config(signature_version="s3v4"),
)

def create_bucket():
    try:
        client.create_bucket(Bucket=BUCKET_NAME)
        print(f"✅ Bucket '{BUCKET_NAME}' created in {REGION}")
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "BucketAlreadyOwnedByYou":
            print(f"ℹ️ Bucket '{BUCKET_NAME}' already exists — skipping")
        else:
            print(f"❌ Failed: {code} — {e}")

if __name__ == "__main__":
    create_bucket()