# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import json
import os

from django.conf import settings
from django.db import transaction
from django.utils.crypto import salted_hmac
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from redis.exceptions import RedisError
from rest_framework import serializers
from rest_framework.response import Response

from plane.authentication.email_verification import (
    POLICY_KEY,
    VerificationError,
    account_proof,
    issue_code,
    policy_version,
    read_challenge,
    verify_code,
)
from plane.authentication.rate_limit import is_authentication_rate_limited
from plane.license.models import Instance, InstanceConfiguration
from plane.license.utils.instance_value import get_configuration_value, get_email_configuration
from plane.license.utils.mail import is_email_configured
from plane.license.utils.microsoft365 import ACTIVE
from plane.utils.cache import invalidate_cache_directly

from .base import BaseAPIView


def _enrollment_delivery_proof():
    password, magic = get_configuration_value(
        [
            {"key": "ENABLE_EMAIL_PASSWORD", "default": os.environ.get("ENABLE_EMAIL_PASSWORD", "1")},
            {"key": "ENABLE_MAGIC_LINK_LOGIN", "default": os.environ.get("ENABLE_MAGIC_LINK_LOGIN", "1")},
        ]
    )
    if password != "1" or magic != "0":
        raise VerificationError("Enable Passwords and turn off Unique codes first.")
    if not is_email_configured():
        raise VerificationError("Configure and test email delivery first.")

    # Bind setup to the active Graph credential or effective SMTP settings, never a pending certificate.
    graph = None
    if settings.SKIP_ENV_VAR:
        graph = (
            InstanceConfiguration.objects.using("default").filter(key=ACTIVE).values_list("value", flat=True).first()
        )
    return salted_hmac(
        "plane.email-verification.delivery", graph or json.dumps(get_email_configuration()), algorithm="sha256"
    ).hexdigest()


@method_decorator(sensitive_post_parameters("code"), name="dispatch")
class EmailVerificationPolicyEndpoint(BaseAPIView):
    """Only an instance administrator who received a code can change the policy."""

    def post(self, request):
        if is_authentication_rate_limited(request, scope="email_policy", identifier=request.user.pk):
            return Response({"error": "Too many attempts. Try again later."}, status=429)
        action = serializers.ChoiceField(choices=["send", "enable", "disable"]).run_validation(
            request.data.get("action")
        )
        try:
            version = policy_version()
            target = "disable" if version else "enable"
            if action == "send":
                handle = issue_code(
                    {
                        "scope": "policy",
                        "email": request.user.email,
                        "proof": account_proof(request.user),
                        "delivery": _enrollment_delivery_proof() if target == "enable" else None,
                        "version": version,
                        "target": target,
                    }
                )
                request.session["email_policy_challenge"] = handle
                return Response({"email": request.user.email, "target": target})

            handle = request.session.get("email_policy_challenge")
            data = read_challenge(handle, "policy")
            if (
                not data
                or data["version"] != version
                or data["target"] != action
                or target != action
                or data["proof"] != account_proof(request.user)
            ):
                raise VerificationError("Request a new code before changing this setting.")
            code = serializers.CharField().run_validation(request.data.get("code"))
            result = verify_code(handle, data, code)
            if result != "valid":
                raise VerificationError("Incorrect or expired verification code.")

            with transaction.atomic():
                Instance.objects.select_for_update().get()
                if policy_version() != version:
                    raise VerificationError("Authentication settings changed. Refresh and try again.")
                if action == "enable" and data.get("delivery") != _enrollment_delivery_proof():
                    raise VerificationError("Email settings changed. Request a new setup code.")
                InstanceConfiguration.objects.update_or_create(
                    key=POLICY_KEY, defaults={"value": "1" if action == "enable" else "0", "category": "AUTHENTICATION"}
                )
            request.session.pop("email_policy_challenge", None)
            for path in ("/api/instances/configurations/", "/api/instances/"):
                invalidate_cache_directly(path=path, user=False)
            return Response({"enabled": action == "enable"})
        except VerificationError as exc:
            return Response({"error": str(exc)}, status=exc.status)
        except RedisError:
            return Response({"error": "Verification is temporarily unavailable."}, status=503)
