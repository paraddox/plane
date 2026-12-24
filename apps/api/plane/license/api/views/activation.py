# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils.html import format_html
from rest_framework import serializers, status
from rest_framework.response import Response

from plane.authentication.activation import ActivationError, receipt_members, site
from plane.authentication.views.app.password_management import generate_password_token
from plane.db.models import Workspace
from plane.license.utils.mail import email_connection, is_email_configured
from plane.license.utils.microsoft365 import MailError
from .base import BaseAPIView


def can_send(origin):
    url = urlsplit(origin)
    return url.scheme == "https" and url.hostname not in ("localhost", "127.0.0.1", "::1") and is_email_configured()


def activation_key(user):
    return f"activation-email:{user.pk}"


def activation_message(user, origin):
    uid, token = generate_password_token(user)
    params = urlencode({"uidb64": uid, "token": token, "email": user.email})
    link = f"{origin}/accounts/reset-password/?{params}"
    connection, sender = email_connection()
    msg = EmailMultiAlternatives(
        "Activate your Plane account",
        f"Welcome to Plane. Set your password to access your workspaces:\n\n{link}",
        sender,
        [user.email],
        connection=connection,
    )
    msg.attach_alternative(
        format_html(
            '<p>Welcome to Plane.</p><p><a href="{}">Set your password</a> to access your workspaces.</p>', link
        ),
        "text/html",
    )
    return msg


class ActivationEmailEndpoint(BaseAPIView):
    """Review a signed roster, then explicitly submit one confirmed address per request."""

    def post(self, request):
        action = serializers.ChoiceField(choices=["preview", "send"]).run_validation(request.data.get("action"))
        receipt = serializers.CharField().run_validation(request.data.get("receipt"))
        try:
            origin = site()
            if action == "preview":
                workspace_id, _, users, skipped = receipt_members(receipt)
                recent = cache.get_many([activation_key(user) for user in users])
                return Response(
                    {
                        "workspace": Workspace.objects.get(pk=workspace_id).name,
                        "site": origin,
                        "can_send": can_send(origin),
                        "skipped": skipped,
                        "recipients": [
                            {
                                "id": str(u.pk),
                                "name": u.display_name,
                                "email": u.email,
                                "submitted": activation_key(u) in recent,
                            }
                            for u in sorted(users, key=lambda u: u.email)
                        ],
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if not can_send(origin) or request.data.get("site") != origin:
                raise ActivationError("Check email settings and the public HTTPS address, then review again.")
            user_id = str(serializers.UUIDField().run_validation(request.data.get("user_id")))
            email = serializers.EmailField().run_validation(request.data.get("confirm_email"))
            with transaction.atomic():
                _, _, users, _ = receipt_members(receipt, user_id=user_id, lock=True)
                if not users or users[0].email != email:
                    raise ActivationError("This account is no longer eligible. Review the recipients again.")
                msg = activation_message(users[0], origin)
                key = activation_key(users[0])
        except (ActivationError, MailError) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Do not keep database locks across an external call. Coalesce double clicks
        # and overlapping admin sessions for the lifetime of the password link.
        if not cache.add(key, True, timeout=settings.PASSWORD_RESET_TIMEOUT):
            return Response({"error": "An activation was already submitted."}, status=status.HTTP_409_CONFLICT)
        try:
            if msg.send() != 1:
                raise MailError("The provider did not accept the activation.")
        except Exception:
            cache.delete(key)
            return Response(
                {"error": "Acceptance not confirmed. Check the mailbox before retrying."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"status": "accepted"})
