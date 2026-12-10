import asyncio
import logging
import smtplib
from email.message import EmailMessage

from core.config import settings

logger = logging.getLogger(__name__)


def _send_sync(message: EmailMessage) -> None:
    # 465 is implicit TLS; anything else must upgrade with STARTTLS - never
    # send a one-time code over a plaintext SMTP session.
    if settings.SMTP_PORT == 465:
        smtp = smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10)
    else:
        smtp = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10)
        smtp.starttls()
    with smtp:
        if settings.SMTP_USERNAME:
            smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD or "")
        smtp.send_message(message)


async def send_email(to: str, subject: str, body: str) -> None:
    """Best-effort: a delivery failure is logged, never raised. Auth routes
    run this as a BackgroundTask, after the response is sent, so neither the
    response nor its timing reveals whether an address has an account.
    test_api.py replaces this function to capture the codes it sends."""
    if not settings.SMTP_HOST:
        if settings.ENVIRONMENT == "development":
            logger.info("SMTP_HOST unset (development) - email to %s not sent:\n%s\n%s", to, subject, body)
        else:
            logger.error("SMTP_HOST is not configured - could not send %r email. Set SMTP_* (see .env.example).", subject)
        return

    message = EmailMessage()
    message["From"] = settings.SMTP_FROM
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    try:
        await asyncio.to_thread(_send_sync, message)
    except (OSError, smtplib.SMTPException):
        logger.exception("Failed to send %r email.", subject)
