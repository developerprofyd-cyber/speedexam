import boto3
from botocore.exceptions import ClientError
from app.core.config import settings


def _get_ses_client():
    if not settings.AWS_ACCESS_KEY_ID or not settings.AWS_SECRET_ACCESS_KEY:
        return None

    try:
        return boto3.client(
            "ses",
            region_name=settings.AWS_REGION,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        )
    except Exception as exc:
        print(f"[OTP EMAIL] SES client init failed: {exc}")
        return None


def send_otp_email(to_email: str, otp: str, student_name: str):
    print(f"[OTP] To: {to_email} | Code: {otp} | Name: {student_name}")

    if not settings.SES_FROM_EMAIL:
        print("[OTP EMAIL] SES sender email is not configured. OTP printed to console only.")
        return False

    ses_client = _get_ses_client()
    if not ses_client:
        print("[OTP EMAIL] SES is unavailable. OTP printed to console only.")
        return False

    html_body = f"""
        <div style="font-family: Arial, sans-serif; max-width: 480px;
                    margin: auto; padding: 32px; background: #f9f9f9;
                    border-radius: 12px;">
            <h2 style="color: #7B2FBE;">QuestX Verification</h2>
            <p>Hi <strong>{student_name}</strong>,</p>
            <p>Use the code below to verify your account:</p>
            <div style="font-size: 36px; font-weight: bold;
                        letter-spacing: 10px; text-align: center;
                        background: #7B2FBE; color: white;
                        padding: 20px; border-radius: 8px; margin: 24px 0;">
                {otp}
            </div>
            <p style="color: #666;">
                This code expires in <strong>5 minutes</strong>.
            </p>
            <p style="color: #666;">
                If you didn't request this, ignore this email.
            </p>
            <hr style="border:none; border-top:1px solid #eee; margin:24px 0;">
            <p style="color: #aaa; font-size: 12px;">— QuestX Team</p>
        </div>
    """

    try:
        ses_client.send_email(
            Source=settings.SES_FROM_EMAIL,
            Destination={"ToAddresses": [to_email]},
            Message={
                "Subject": {"Data": "Your QuestX Verification Code", "Charset": "UTF-8"},
                "Body": {
                    "Html": {"Data": html_body, "Charset": "UTF-8"},
                },
            },
        )
        print(f"[OTP EMAIL SENT] {to_email}")
        return True
    except ClientError as e:
        print(f"[OTP EMAIL] SES send failed for {to_email}: {e.response['Error']['Message']}")
        return False