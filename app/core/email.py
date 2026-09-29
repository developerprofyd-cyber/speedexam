import re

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


def _plain_text(html: str) -> str:
    """A readable text/plain twin of the HTML.

    Every message goes out as multipart/alternative: a mail client that can't
    or won't render HTML still shows something useful, and text-free HTML mail
    is a spam signal in its own right.
    """
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|h[1-6]|li)>", "\n", text)
    # Keep the destination of a link, which is the whole point in plain text.
    text = re.sub(r'(?is)<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'"))
    lines = [line.strip() for line in text.splitlines()]
    out, blank = [], False
    for line in lines:
        if not line:
            blank = True
            continue
        if out and blank:
            out.append("")
        out.append(line)
        blank = False
    return "\n".join(out).strip()


def _send_mime(
    to_email: str,
    subject: str,
    html_body: str,
    *,
    attachment: tuple[str, bytes, str] | None = None,
    unsubscribe_url: str | None = None,
):
    """Send one message. Raw MIME, so it can carry a text part, an attachment
    and the List-Unsubscribe headers."""
    print(
        f"[EMAIL] To: {to_email} | Subject: {subject} | "
        f"attachment: {bool(attachment)} | unsubscribe: {bool(unsubscribe_url)}"
    )

    if not settings.SES_FROM_EMAIL:
        print("[EMAIL] SES sender email is not configured. Email printed to console only.")
        return False

    ses_client = _get_ses_client()
    if not ses_client:
        print("[EMAIL] SES is unavailable. Email printed to console only.")
        return False

    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.utils import formataddr, formatdate, make_msgid

    message = MIMEMultipart("mixed")
    message["Subject"] = subject
    message["From"] = formataddr((settings.COMPANY_LEGAL_NAME or "Quest X", settings.SES_FROM_EMAIL))
    message["To"] = to_email
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=settings.SES_FROM_EMAIL.split("@")[-1])
    if settings.SUPPORT_REPLY_TO or settings.COMPANY_EMAIL:
        message["Reply-To"] = settings.SUPPORT_REPLY_TO or settings.COMPANY_EMAIL

    if unsubscribe_url:
        # RFC 2369 + RFC 8058: the unsubscribe button mail clients show, and
        # the one-click POST Gmail and Yahoo require of bulk senders.
        targets = f"<{unsubscribe_url}>"
        if settings.SUPPORT_REPLY_TO or settings.COMPANY_EMAIL:
            targets += f", <mailto:{settings.SUPPORT_REPLY_TO or settings.COMPANY_EMAIL}?subject=unsubscribe>"
        message["List-Unsubscribe"] = targets
        message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

    body = MIMEMultipart("alternative")
    body.attach(MIMEText(_plain_text(html_body), "plain", "utf-8"))
    body.attach(MIMEText(html_body, "html", "utf-8"))
    message.attach(body)

    if attachment:
        filename, content, mime_type = attachment
        part = MIMEApplication(content, _subtype=(mime_type.split("/")[-1] or "octet-stream"))
        part.add_header("Content-Disposition", "attachment", filename=filename)
        message.attach(part)

    try:
        ses_client.send_raw_email(
            Source=settings.SES_FROM_EMAIL,
            Destinations=[to_email],
            RawMessage={"Data": message.as_bytes()},
        )
        print(f"[EMAIL SENT] {to_email}" + (f" (+{attachment[0]})" if attachment else ""))
        return True
    except ClientError as e:
        print(f"[EMAIL] SES send failed for {to_email}: {e.response['Error']['Message']}")
        return False


def send_email(
    to_email: str,
    subject: str,
    html_body: str,
    *,
    unsubscribe_url: str | None = None,
):
    return _send_mime(to_email, subject, html_body, unsubscribe_url=unsubscribe_url)


def _postal_address() -> str:
    """The sender's physical address, which CAN-SPAM requires in the message."""
    parts = [
        settings.COMPANY_LEGAL_NAME,
        settings.COMPANY_ADDRESS_LINE1,
        settings.COMPANY_ADDRESS_LINE2,
        ", ".join(p for p in [settings.COMPANY_CITY, settings.COMPANY_STATE] if p)
        + (f" {settings.COMPANY_POSTAL_CODE}" if settings.COMPANY_POSTAL_CODE else ""),
        settings.COMPANY_COUNTRY,
    ]
    return ", ".join(p.strip() for p in parts if p and p.strip())


def _shell(title: str, inner: str, *, unsubscribe_url: str | None = None,
           why: str | None = None) -> str:
    """The frame every message shares.

    The footer carries what a legitimate sender is expected to say: who sent
    it, a physical address, why this person is receiving it, and — for mail
    that isn't transactional — how to stop it.
    """
    foot = [f'<p style="color:#888; font-size:13px; margin:0 0 6px;">— The {settings.COMPANY_LEGAL_NAME or "Quest X"} Team</p>']
    if why:
        foot.append(f'<p style="color:#9a9aa8; font-size:11px; margin:0 0 6px;">{why}</p>')
    if unsubscribe_url:
        # A real button, not a grey afterthought at the bottom: someone who
        # wants out should find it immediately. Burying it is what makes
        # people hit "report spam" instead, which costs far more.
        foot.append(
            '<p style="margin:0 0 10px;">'
            f'<a href="{unsubscribe_url}" '
            'style="display:inline-block; padding:9px 18px; border-radius:8px;'
            ' border:1px solid #c9c4d8; background:#ffffff; color:#4A1D8C;'
            ' font-size:13px; font-weight:bold; text-decoration:none;">'
            "Unsubscribe</a></p>"
            '<p style="color:#9a9aa8; font-size:11px; margin:0 0 6px;">'
            "You will still receive essential account messages such as"
            " sign-in codes and payment receipts.</p>"
        )
    address = _postal_address()
    if address:
        foot.append(f'<p style="color:#b0b0bb; font-size:11px; margin:0;">{address}</p>')

    return f"""
        <div style="font-family: Arial, sans-serif; max-width: 540px; margin: auto;
                    padding: 28px; background: #f7f7fb; border-radius: 14px;">
            <h2 style="color: #4A1D8C; margin-top: 0;">{title}</h2>
            {inner}
            <hr style="border:none; border-top:1px solid #e2e2ea; margin:24px 0;">
            {"".join(foot)}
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
    return send_email(
        to_email, "You've been added to QuestX",
        _shell("Welcome to QuestX", inner,
               why="You are receiving this because an organization added this address to Quest X."),
    )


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
    unsubscribe_url: str | None = None,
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
        _shell("A quiz has been scheduled for you", inner,
               unsubscribe_url=unsubscribe_url,
               why="You are receiving this because your school scheduled a quiz for your Quest X account."),
        unsubscribe_url=unsubscribe_url,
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
    unsubscribe_url: str | None = None,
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
    inner = f"""
        <p>Hi <strong>{student_name}</strong>,</p>
        {checkout_line}
        <p>If you already completed your payment, please disregard this message.</p>
    """
    html_body = _shell(
        "Quest X payment reminder", inner,
        unsubscribe_url=unsubscribe_url,
        why="You are receiving this because this address has a Quest X account without active access.",
    )
    return send_email(to_email, subject, html_body, unsubscribe_url=unsubscribe_url)


def send_email_with_attachment(
    to_email: str,
    subject: str,
    html_body: str,
    attachment: tuple[str, bytes, str] | None = None,
    *,
    unsubscribe_url: str | None = None,
):
    """`send_email` with a file attached — (filename, bytes, mime type)."""
    return _send_mime(
        to_email, subject, html_body,
        attachment=attachment, unsubscribe_url=unsubscribe_url,
    )


def send_payment_confirmation_email(
    to_email: str,
    customer_name: str,
    invoice: dict,
    pdf_bytes: bytes | None = None,
    portal_url: str | None = None,
):
    """Confirms the payment and carries the invoice PDF.

    One email rather than two: a separate "you paid" note and "here's your
    invoice" note arriving together reads as duplicate mail.
    """
    currency = (invoice.get("currency") or "USD").upper()
    total = float(invoice.get("total") or 0)
    number = invoice.get("invoice_number") or ""
    items = invoice.get("line_items") or []
    what = items[0].get("description") if items else "Quest X access"

    link = (
        f'<p style="margin:24px 0;"><a href="{portal_url}" '
        'style="background:#7B2FBE;color:#fff;padding:12px 20px;border-radius:8px;'
        'text-decoration:none;font-weight:bold;">View your invoices</a></p>'
        if portal_url else ""
    )

    inner = f"""
        <p>Hi <strong>{customer_name or 'there'}</strong>,</p>
        <p>Thank you — your payment has been received and your Quest X access is active.</p>
        <table style="width:100%; border-collapse:collapse; margin:20px 0; font-size:14px;">
            <tr><td style="padding:6px 0; color:#666;">Invoice</td>
                <td style="padding:6px 0; text-align:right;"><strong>{number}</strong></td></tr>
            <tr><td style="padding:6px 0; color:#666;">Amount paid</td>
                <td style="padding:6px 0; text-align:right;"><strong>${total:,.2f} {currency}</strong></td></tr>
            <tr><td style="padding:6px 0; color:#666;">For</td>
                <td style="padding:6px 0; text-align:right;">{what}</td></tr>
        </table>
        <p>Your invoice is attached as a PDF. You can also view and download it any
           time from the billing page in your portal.</p>
        {link}
        <p style="font-size:13px; color:#666;">
            Something not right with this charge? Our refund policy is at
            <a href="{settings.INVOICE_REFUND_POLICY_URL}">{settings.INVOICE_REFUND_POLICY_URL}</a>.
        </p>
    """

    subject = f"Payment received — invoice {number}"
    html = _shell("Payment confirmed", inner)

    if pdf_bytes:
        return send_email_with_attachment(
            to_email, subject, html,
            (f"invoice-{number}.pdf", pdf_bytes, "application/pdf"),
        )
    return send_email(to_email, subject, html)
