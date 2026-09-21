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


def send_email(to_email: str, subject: str, html_body: str):
    print(f"[EMAIL] To: {to_email} | Subject: {subject}")

    if not settings.SES_FROM_EMAIL:
        print("[EMAIL] SES sender email is not configured. Email printed to console only.")
        return False

    ses_client = _get_ses_client()
    if not ses_client:
        print("[EMAIL] SES is unavailable. Email printed to console only.")
        return False

    try:
        ses_client.send_email(
            Source=settings.SES_FROM_EMAIL,
            Destination={"ToAddresses": [to_email]},
            Message={
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {
                    "Html": {"Data": html_body, "Charset": "UTF-8"},
                },
            },
        )
        print(f"[EMAIL SENT] {to_email}")
        return True
    except ClientError as e:
        print(f"[EMAIL] SES send failed for {to_email}: {e.response['Error']['Message']}")
        return False


def _shell(title: str, inner: str) -> str:
    return f"""
        <div style="font-family: Arial, sans-serif; max-width: 540px; margin: auto;
                    padding: 28px; background: #f7f7fb; border-radius: 14px;">
            <h2 style="color: #4A1D8C; margin-top: 0;">{title}</h2>
            {inner}
            <hr style="border:none; border-top:1px solid #e2e2ea; margin:24px 0;">
            <p style="color: #888; font-size: 13px;">— QuestX Team</p>
        </div>
    """


def send_student_welcome_email(
    to_email: str,
    student_name: str,
    organization_name: str | None = None,
    login_url: str | None = None,
):
    """Sent when an organization adds a student to QuestX."""
    org_line = (
        f"<strong>{organization_name}</strong> has added you to QuestX."
        if organization_name
        else "You've been added to QuestX."
    )
    link = (
        f'<p><a href="{login_url}" style="color:#7B2FBE;">Sign in to QuestX</a> '
        "with this email address.</p>"
        if login_url
        else "<p>Sign in to QuestX with this email address.</p>"
    )
    inner = f"""
        <p>Hi <strong>{student_name or 'there'}</strong>,</p>
        <p>{org_line}</p>
        {link}
    """
    return send_email(to_email, "You've been added to QuestX", _shell("Welcome to QuestX", inner))


def _fmt_in_zone(dt_utc, tz_name: str | None) -> str:
    """Naive-UTC datetime -> "Mon 12 Oct 2026, 1:07 PM (Asia/Karachi)"."""
    from datetime import timezone as _tz
    from zoneinfo import ZoneInfo

    aware = dt_utc.replace(tzinfo=_tz.utc)
    label = "UTC"
    if tz_name:
        try:
            aware = aware.astimezone(ZoneInfo(tz_name))
            label = tz_name
        except Exception:
            pass
    return aware.strftime("%a %d %b %Y, %I:%M %p").replace(", 0", ", ") + f" ({label})"


def send_quiz_schedule_email(
    to_email: str,
    student_name: str,
    quiz_title: str,
    opens_at,
    closes_at=None,
    organization_name: str | None = None,
    tz_name: str | None = None,
):
    """Sent to a student when their organization schedules a quiz.

    `opens_at` / `closes_at` are naive-UTC datetimes.
    """
    when = f"<p><strong>Opens:</strong> {_fmt_in_zone(opens_at, tz_name)}</p>"
    if closes_at:
        when += f"<p><strong>Closes:</strong> {_fmt_in_zone(closes_at, tz_name)}</p>"
    by = f" by {organization_name}" if organization_name else ""
    inner = f"""
        <p>Hi <strong>{student_name or 'there'}</strong>,</p>
        <p>The quiz <strong>{quiz_title}</strong> has been scheduled{by}.</p>
        {when}
        <p>Sign in to QuestX during this window to take the quiz.</p>
    """
    return send_email(
        to_email,
        f"Quiz scheduled: {quiz_title}",
        _shell("A quiz has been scheduled for you", inner),
    )


def send_org_quiz_assigned_email(
    to_email: str,
    organization_name: str,
    quiz_title: str,
    schedule_url: str | None = None,
):
    """Sent to an organization when an admin assigns a quiz to its students.

    The org must schedule a start window before its students can see the quiz.
    """
    link = (
        f'<p style="margin:24px 0;"><a href="{schedule_url}" '
        'style="background:#7B2FBE;color:#fff;padding:12px 20px;border-radius:8px;'
        'text-decoration:none;font-weight:bold;">Schedule this quiz</a></p>'
        if schedule_url
        else "<p>Sign in to QuestX and open <strong>Schedule Quizzes</strong>.</p>"
    )
    inner = f"""
        <p>Hi <strong>{organization_name or 'there'}</strong>,</p>
        <p>The administrator has assigned the quiz
           <strong>{quiz_title}</strong> to your students.</p>
        <p>Your students <strong>won't see this quiz yet</strong>. Pick the date
           and time window during which they may take it — the quiz is released
           to them as soon as you save the schedule.</p>
        {link}
    """
    return send_email(
        to_email,
        f"Action needed: schedule \"{quiz_title}\" for your students",
        _shell("A quiz needs scheduling", inner),
    )


def send_payment_reminder_email(
    to_email: str,
    student_name: str,
    amount: float = 10.0,
    currency: str = "USD",
    instructions_url: str | None = None,
):
    subject = "QuestX payment reminder"
    checkout_line = (
        f"<p>Please complete your payment of <strong>{currency} {amount:.2f}</strong> "
        "to activate your QuestX subscription.</p>"
    )
    if instructions_url:
        checkout_line += (
            f"<p><a href=\"{instructions_url}\">Click here to pay now</a>.</p>"
        )
    html_body = f"""
        <div style=\"font-family: Arial, sans-serif; max-width: 520px;
                    margin: auto; padding: 28px; background: #f7f7f7;
                    border-radius: 12px;\">
            <h2 style=\"color: #2E3A59;\">QuestX Payment Reminder</h2>
            <p>Hi <strong>{student_name}</strong>,</p>
            {checkout_line}
            <p>If you already completed your payment, please disregard this message.</p>
            <hr style=\"border:none; border-top:1px solid #ddd; margin:24px 0;\">
            <p style=\"color: #777; font-size: 14px;\">— QuestX Team</p>
        </div>
    """
    return send_email(to_email, subject, html_body)
