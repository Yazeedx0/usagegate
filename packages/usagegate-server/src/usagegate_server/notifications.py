import asyncio
import hmac
import ipaddress
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx


class Webhook:
    """Only operator-pinned, public literal IPs with valid TLS certificates."""

    def __init__(self, url: str, secret: bytes):
        minimum = 32
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.port not in (None, 443)
            or parsed.username
            or not parsed.hostname
            or "%" in parsed.netloc
            or len(secret) < minimum
        ):
            raise ValueError("Invalid destination or signing key")
        ip = ipaddress.ip_address(parsed.hostname)
        if not ip.is_global or ip.is_multicast or parsed.netloc not in (str(ip), f"[{ip}]"):
            raise ValueError("Expected a public IP")
        self.url = url
        self.secret = secret

    async def __call__(self, payload: bytes) -> None:
        signature = hmac.digest(self.secret, payload, "sha256").hex()
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client:
            response = await client.post(
                self.url,
                content=payload,
                headers={"Content-Type": "application/json", "X-UsageGate-Signature": signature},
            )
            response.raise_for_status()


class Email:
    def __init__(self, relay: str, sender: str, recipient: str):
        self.relay = relay
        self.sender = sender
        self.recipient = recipient

    def send(self, payload: bytes) -> None:
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = self.recipient
        message["Subject"] = "UsageGate financial alert"
        message.set_content(payload.decode())
        with smtplib.SMTP_SSL(self.relay, timeout=5, context=ssl.create_default_context()) as smtp:
            smtp.send_message(message)

    async def __call__(self, payload: bytes) -> None:
        await asyncio.to_thread(self.send, payload)
