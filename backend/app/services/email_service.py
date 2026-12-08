import logging
import smtplib
from email.message import EmailMessage

import httpx

from app.core.config import settings

logger = logging.getLogger("app.email")

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"
# A slow mail provider must not hang the request that asked for the code.
EMAIL_TIMEOUT_SECONDS = 15


class EmailDeliveryError(RuntimeError):
    """The mail provider refused or could not be reached."""


class EmailService:
    """Sends transactional email.

    In order of preference:
    - Brevo's HTTPS API (BREVO_API_KEY). Render's free plan blocks outbound SMTP ports, so
      an HTTPS API is the only way to send from it.
    - SMTP (SMTP_HOST, plus SMTP_USERNAME/SMTP_PASSWORD), for hosts that allow it.
    - Neither: outside production the message is logged so local sign-up and password
      reset stay usable. In production only the failure is logged - a verification code in
      the logs would let anyone who can read them take over the account.
    """

    def send_otp_email(self, to_email: str, code: str) -> None:
        subject = "Your InterviewAI verification code"
        body = f"Your verification code is {code}. It expires in {settings.OTP_EXPIRE_MINUTES} minutes."

        if settings.BREVO_API_KEY:
            self._send_brevo(to_email, subject, body)
        elif settings.SMTP_HOST:
            self._send_smtp(to_email, subject, body)
        elif settings.ENVIRONMENT == "production":
            logger.error("No email provider configured (BREVO_API_KEY or SMTP_HOST); code to %s not sent", to_email)
        else:
            logger.info("OTP email (no email provider configured) -> %s: %s", to_email, body)

    @staticmethod
    def _send_brevo(to_email: str, subject: str, body: str) -> None:
        response = httpx.post(
            BREVO_SEND_URL,
            headers={"api-key": str(settings.BREVO_API_KEY), "accept": "application/json"},
            json={
                "sender": {"email": settings.SMTP_FROM_EMAIL, "name": settings.EMAIL_FROM_NAME},
                "to": [{"email": to_email}],
                "subject": subject,
                "textContent": body,
            },
            timeout=EMAIL_TIMEOUT_SECONDS,
        )
        if response.status_code >= 400:
            # Brevo's error text names the problem (e.g. an unverified sender), never the key.
            raise EmailDeliveryError(f"Brevo refused the email ({response.status_code}): {response.text[:300]}")

    @staticmethod
    def _send_smtp(to_email: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = settings.SMTP_FROM_EMAIL
        message["To"] = to_email
        message.set_content(body)

        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=EMAIL_TIMEOUT_SECONDS) as server:
            server.starttls()
            if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            server.send_message(message)
