"""Transactional email: Brevo over HTTPS, SMTP, and never a code in production logs."""

import httpx
import pytest

from app.core.config import settings
from app.services import email_service
from app.services.email_service import EmailDeliveryError, EmailService


@pytest.fixture()
def sent(monkeypatch):
    calls: list[dict] = []

    def fake_post(url, headers, json, timeout):
        calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return httpx.Response(calls[-1].get("status", 201), text='{"messageId":"x"}')

    monkeypatch.setattr(email_service.httpx, "post", fake_post)
    return calls


def test_brevo_sends_over_https_when_configured(monkeypatch, sent):
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "sender@example.com")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")  # Brevo still wins

    EmailService().send_otp_email("user@example.com", "654321")

    (call,) = sent
    assert call["url"] == email_service.BREVO_SEND_URL
    assert call["headers"]["api-key"] == "xkeysib-test"
    assert call["json"]["sender"]["email"] == "sender@example.com"
    assert call["json"]["to"] == [{"email": "user@example.com"}]
    assert "654321" in call["json"]["textContent"]
    assert call["timeout"] == email_service.EMAIL_TIMEOUT_SECONDS


def test_brevo_refusal_raises(monkeypatch):
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setattr(
        email_service.httpx, "post", lambda *a, **k: httpx.Response(400, text='{"message":"sender not valid"}')
    )
    with pytest.raises(EmailDeliveryError, match="sender not valid"):
        EmailService().send_otp_email("user@example.com", "654321")


def test_production_without_a_provider_never_logs_the_code(monkeypatch, caplog):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with caplog.at_level("INFO", logger="app.email"):
        EmailService().send_otp_email("user@example.com", "654321")
    assert "654321" not in caplog.text
    assert "No email provider configured" in caplog.text


def test_failed_delivery_answers_like_an_unknown_email(client, monkeypatch):
    def boom(self, to, code):
        raise EmailDeliveryError("down")

    monkeypatch.setattr(EmailService, "send_otp_email", boom)
    registered = client.post(
        "/api/v1/auth/register", json={"email": "real@example.com", "password": "Str0ng!pass", "full_name": "Real User"}
    )
    assert registered.status_code == 201, registered.text

    known = client.post("/api/v1/auth/forgot-password", json={"email": "real@example.com"})
    unknown = client.post("/api/v1/auth/forgot-password", json={"email": "nobody@example.com"})

    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
