import resend
import asyncio
from app.core.config import settings                  # ← from settings, not os.getenv

resend.api_key = settings.RESEND_API_KEY              # ← set once at import time

def send_otp_email(to_email: str, otp: str, student_name: str):
    resend.Emails.send({
        "from": settings.RESEND_FROM_EMAIL,
        "to": to_email,
        "subject": "Your QuestX Verification Code",
        "html": f"""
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
    })