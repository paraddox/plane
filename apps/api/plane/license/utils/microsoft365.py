# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Instance-wide app-only Microsoft Graph mail. No delegated or mailbox read permissions."""

import base64
import json
import os
from datetime import datetime, time, timezone
from functools import lru_cache
from urllib.parse import quote

import httpx
import msal
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.mail.backends.base import BaseEmailBackend

from plane.license.models import InstanceConfiguration
from plane.license.utils.encryption import decrypt_data, encrypt_data

ACTIVE = "MICROSOFT365_EMAIL"
PENDING = "MICROSOFT365_EMAIL_PENDING"
PRIVATE_KEYS = (ACTIVE, PENDING)
GRAPH = "https://graph.microsoft.com"


class MailError(Exception):
    """A message safe to display to the administrator (never raw OAuth or Graph responses)."""


class MailThrottled(MailError):
    def __init__(self, retry_after):
        super().__init__("Microsoft Graph is throttling mail. Try again later.")
        # A missing or malformed delay leaves the retry schedule to the caller.
        self.retry_after = int(retry_after) if retry_after and retry_after.isdecimal() else None


def create_certificate(expires_on):
    if not os.getenv("SECRET_KEY"):
        raise MailError("Set a stable SECRET_KEY on the API and workers before generating a certificate.")
    now = datetime.now(timezone.utc)
    if expires_on <= now.date():
        raise MailError("Choose a future expiration date.")
    # Microsoft's Entra self-signed certificate profile: RSA 2048, SHA-256.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Plane Microsoft 365 mail")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .serial_number(x509.random_serial_number())
        .public_key(key.public_key())
        .not_valid_before(now)
        .not_valid_after(datetime.combine(expires_on, time.min, tzinfo=timezone.utc))
        .sign(key, hashes.SHA256())
    )
    return {
        "certificate": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
        "fingerprint": cert.fingerprint(hashes.SHA256()).hex(),
        "expires_at": cert.not_valid_after_utc.isoformat(),
    }


def save_config(key, config):
    encrypted = encrypt_data(json.dumps(config)) if config else ""
    if config and not encrypted:
        raise MailError("Unable to protect the Microsoft 365 credential.")
    InstanceConfiguration.objects.update_or_create(
        key=key, defaults={"value": encrypted, "is_encrypted": True, "category": "EMAIL"}
    )


def load_config(key=ACTIVE):
    value = InstanceConfiguration.objects.using("default").filter(key=key).values_list("value", flat=True).first()
    if not value:
        return None
    decrypted = decrypt_data(value)
    if not decrypted:
        raise MailError("Cannot decrypt the Microsoft 365 configuration. Check the instance secret key.")
    return json.loads(decrypted)


def check_expiration(config):
    if datetime.fromisoformat(config["expires_at"]) <= datetime.now(timezone.utc):
        raise MailError("The Microsoft 365 certificate has expired. Generate and register a replacement.")


def _client(tenant_id, client_id, certificate, private_key):
    return msal.ConfidentialClientApplication(
        client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        client_credential={"private_key": private_key, "public_certificate": certificate},
        instance_discovery=False,
        # Same network timeout as the existing Plane test_email command.
        timeout=30,
    )


# A Plane instance has one active sender. MSAL handles token reuse and renewal in-process.
_cached_client = lru_cache(maxsize=1)(_client)


def access_token(config, *, fresh=False):
    check_expiration(config)
    try:
        factory = _client if fresh else _cached_client
        app = factory(config["tenant_id"], config["client_id"], config["certificate"], config["private_key"])
        result = app.acquire_token_for_client(scopes=[f"{GRAPH}/.default"])
    except Exception:
        raise MailError("Could not authenticate with Microsoft Entra. Check tenant ID and network access.") from None
    if not result.get("access_token"):
        raise MailError(
            "Microsoft Entra rejected the credentials. Check the application ID and registered certificate."
        )
    return result["access_token"]


class GraphEmailBackend(BaseEmailBackend):
    def __init__(self, config, *, fresh=False):
        super().__init__()
        self.config = config
        self.fresh = fresh

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            if not message.recipients():
                continue
            # Reuse Django's encoded headers, alternative parts and attachments verbatim.
            payload = base64.b64encode(message.message().as_bytes(linesep="\r\n"))
            token = access_token(self.config, fresh=self.fresh)
            try:
                response = httpx.post(
                    f"{GRAPH}/v1.0/users/{quote(self.config['sender'], safe='@')}/sendMail",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
                    content=payload,
                    follow_redirects=False,
                )
            except httpx.HTTPError:
                raise MailError(
                    "Microsoft Graph did not confirm acceptance. Check Sent Items before retrying."
                ) from None
            if response.status_code == 403:
                raise MailError("Microsoft Graph denied sending. Check Application Mail.Send for this mailbox.")
            if response.status_code == 404:
                raise MailError("Microsoft Graph could not find the sender mailbox. Use its user principal name.")
            if response.status_code == 429:
                raise MailThrottled(response.headers.get("Retry-After"))
            if response.status_code != 202:
                raise MailError(f"Microsoft Graph did not accept the email (HTTP {response.status_code}).")
            sent += 1
        return sent
