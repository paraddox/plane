# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Email challenges for password logins and instance policy confirmation."""

import hashlib
import json
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils.crypto import salted_hmac

from plane.authentication.rate_limit import MAGIC_CODE_FAILED_ATTEMPT_LIMIT
from plane.db.models import UserBrowserTrust
from plane.license.models import InstanceConfiguration
from plane.license.utils.mail import email_connection
from plane.settings.redis import redis_instance

POLICY_KEY = "REQUIRE_EMAIL_CODE"
# Use Plane's existing six-digit email code lifetime and resend budget.
CODE_LIFETIME = 600
SEND_LIMIT = 3
# Chromium caps persistent cookies at 400 days. Refresh on successful password login.
TRUST_LIFETIME = int(timedelta(days=400).total_seconds())


class VerificationError(Exception):
    """A message safe to display without exposing the provider's error body."""

    def __init__(self, message, *, status=400):
        super().__init__(message)
        self.status = status


def policy_version():
    # Turning the policy off and back on invalidates all prior trust and challenges.
    enabled_at = (
        InstanceConfiguration.objects.using("default")
        .filter(key=POLICY_KEY, value="1")
        .values_list("updated_at", flat=True)
        .first()
    )
    return enabled_at.isoformat() if enabled_at else None


def _digest(purpose, data):
    return salted_hmac(f"plane.email-verification.{purpose}", data, algorithm="sha256").hexdigest()


def account_proof(user):
    return _digest("account", f"{user.pk}:{user.email}:{user.get_session_auth_hash()}")


def forget_browsers(user):
    UserBrowserTrust.objects.filter(user=user).delete()


def _trust_cookie(scope):
    return "plane_trusted_admin_browser" if scope == "admin" else "plane_trusted_browser"


def _trust_salt(user, version, generation):
    return f"email-trust:{version}:{account_proof(user)}:{generation}"


def trusted_generation(request, user, scope, version):
    name = _trust_cookie(scope)
    if name not in request.COOKIES:
        return None
    generation = (
        UserBrowserTrust.objects.using("default").filter(user=user).values_list("generation", flat=True).first()
    )
    if not generation:
        return None
    cookie = request.get_signed_cookie(
        name, default=None, salt=_trust_salt(user, version, generation), max_age=TRUST_LIFETIME
    )
    return generation if cookie == "trusted" else None


def trust_browser(response, user, scope, version, *, generation=None):
    # Only a fresh code can create a generation. Never undo a concurrent revocation on refresh.
    if generation is None:
        record, _ = UserBrowserTrust.objects.get_or_create(user=user)
        generation = record.generation
    response.set_signed_cookie(
        _trust_cookie(scope),
        "trusted",
        salt=_trust_salt(user, version, generation),
        path="/api/instances/admins/" if scope == "admin" else "/auth/",
        max_age=TRUST_LIFETIME,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
    )


def _challenge_key(handle):
    return "email_challenge:" + hashlib.sha256(handle.encode()).hexdigest()


def _budget_key(email):
    return "email_attempts:" + _digest("attempts", email)


def read_challenge(handle, scope):
    if not handle:
        return None
    raw = redis_instance().get(_challenge_key(handle))
    if not raw:
        return None
    data = json.loads(raw)
    return data if data["scope"] == scope else None


# Reserve the send budget before calling the provider. Number overlapping
# resends without invalidating the delivered code while mail is in flight.
ISSUE_CODE = """
local challenge
if ARGV[1] ~= '' then
    local current = redis.call('GET', KEYS[1])
    if not current then return 'expired' end
    challenge = cjson.decode(current)
    if challenge.digest ~= ARGV[1] then return 'expired' end
end
if tonumber(redis.call('GET', KEYS[3]) or 0) >= tonumber(ARGV[5]) then return 'limited' end
local sends = redis.call('INCR', KEYS[2])
if sends == 1 then redis.call('EXPIRE', KEYS[2], ARGV[3]) end
if sends > tonumber(ARGV[4]) then return 'limited' end
if not challenge then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 0
end
challenge.requested = (challenge.requested or 0) + 1
redis.call('SET', KEYS[1], cjson.encode(challenge), 'KEEPTTL')
return challenge.requested
"""

ACTIVATE_RESEND = """
local current = redis.call('GET', KEYS[1])
if not current then return 0 end
local challenge = cjson.decode(current)
local sequence = tonumber(ARGV[1])
if sequence > (challenge.delivered or 0) then
    challenge.delivered = sequence
    challenge.digest = ARGV[2]
    redis.call('SET', KEYS[1], cjson.encode(challenge), 'KEEPTTL')
end
return 1
"""

VERIFY_CODE = """
local current = redis.call('GET', KEYS[1])
if not current or cjson.decode(current).digest ~= ARGV[1] then return 'expired' end
if tonumber(redis.call('GET', KEYS[2]) or 0) >= tonumber(ARGV[3]) then return 'limited' end
if ARGV[1] == ARGV[2] then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
    return 'valid'
end
local failures = redis.call('INCR', KEYS[2])
if failures == 1 then redis.call('EXPIRE', KEYS[2], ARGV[4]) end
if failures >= tonumber(ARGV[3]) then
    redis.call('DEL', KEYS[1])
    return 'limited'
end
return 'invalid'
"""


def issue_code(data, handle=None):
    handle = handle or secrets.token_urlsafe()
    code = f"{secrets.randbelow(1_000_000):06d}"
    digest = _digest("code", f"{handle}:{code}")
    budget = _budget_key(data["email"])
    redis = redis_instance()
    key = _challenge_key(handle)
    sequence = redis.eval(
        ISSUE_CODE,
        3,
        key,
        budget + ":sent",
        budget,
        data.get("digest", ""),
        "" if "digest" in data else json.dumps({**data, "digest": digest}),
        CODE_LIFETIME,
        SEND_LIMIT,
        MAGIC_CODE_FAILED_ATTEMPT_LIMIT,
    )
    if sequence == b"limited":
        raise VerificationError("Too many code requests or attempts. Try again later.", status=429)
    if not isinstance(sequence, int):
        raise VerificationError("This verification has expired. Start again.")

    purpose = "confirm two-step verification settings" if data["scope"] == "policy" else "sign in"
    try:
        connection, sender = email_connection(timeout=30)
        accepted = EmailMessage(
            subject="Your Plane verification code",
            body=(
                f"Use this code to {purpose} in Plane:\n\n{code}\n\n"
                "Only the latest code works. Your verification expires 10 minutes after the first request.\n"
                "Never share this code. If you did not request it, contact your administrator."
            ),
            from_email=sender,
            to=[data["email"]],
            connection=connection,
        ).send()
    except Exception:
        accepted = 0
    if accepted != 1:
        if sequence:
            raise VerificationError("Plane could not send a new code. Use your previous code if it has not expired.")
        # A new handle is private until the first send succeeds.
        redis.delete(key)
        raise VerificationError("Plane could not send a verification code. Try again or contact your administrator.")
    if sequence and not redis.eval(ACTIVATE_RESEND, 1, key, sequence, digest):
        raise VerificationError("This verification has expired. Start again.")
    return handle


def verify_code(handle, data, code):
    budget = _budget_key(data["email"])
    return (
        redis_instance()
        .eval(
            VERIFY_CODE,
            3,
            _challenge_key(handle),
            budget,
            budget + ":sent",
            data["digest"],
            _digest("code", f"{handle}:{code.strip()}"),
            MAGIC_CODE_FAILED_ATTEMPT_LIMIT,
            CODE_LIFETIME,
        )
        .decode()
    )
