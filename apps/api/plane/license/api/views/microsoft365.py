# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.conf import settings
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.response import Response

from plane.license.models import Instance
from plane.license.utils.mail import graph_sender
from plane.license.utils.microsoft365 import (
    ACTIVE,
    PENDING,
    GraphEmailBackend,
    MailError,
    access_token,
    create_certificate,
    load_config,
    save_config,
)
from plane.utils.cache import invalidate_cache_directly
from .base import BaseAPIView
from .configuration import clear_smtp, send_test_email, skip_disabled_backlog


class SenderSerializer(serializers.Serializer):
    tenant_id = serializers.UUIDField()
    client_id = serializers.UUIDField()
    sender = serializers.EmailField()
    sender_name = serializers.CharField(allow_blank=True, default="")
    fingerprint = serializers.CharField()

    def validate_sender_name(self, value):
        if "\r" in value or "\n" in value:
            raise serializers.ValidationError("Invalid sender name.")
        return value


def public_config(key):
    config = load_config(key)
    if not config:
        return None
    fields = ("certificate", "fingerprint", "expires_at", "tenant_id", "client_id", "sender", "sender_name")
    return {field: config[field] for field in fields if field in config}


def state():
    return Response(
        {
            "managed": settings.SKIP_ENV_VAR,
            "active": public_config(ACTIVE),
            "pending": public_config(PENDING),
        }
    )


def credential(fingerprint):
    for key in (PENDING, ACTIVE):
        config = load_config(key)
        if config and config["fingerprint"] == fingerprint:
            return key, config
    raise MailError("The certificate changed. Reload the settings and try again.")


class Microsoft365Endpoint(BaseAPIView):
    def get(self, request):
        try:
            return state()
        except MailError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    def post(self, request):
        if not settings.SKIP_ENV_VAR:
            return Response({"error": "Email is managed by environment variables."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return self.configure(request.data)
        except MailError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    def configure(self, data):
        action = serializers.ChoiceField(choices=["generate", "check", "test", "enable"]).run_validation(
            data.get("action")
        )
        if action == "generate":
            expires_on = serializers.DateField().run_validation(data.get("expires_on"))
            certificate = create_certificate(expires_on)
            with transaction.atomic():
                Instance.objects.select_for_update().first()
                save_config(PENDING, certificate)
            return state()

        serializer = SenderSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        sender = serializer.data
        key, current = credential(sender["fingerprint"])
        config = {**current, **sender}
        if action == "test":
            recipient = serializers.EmailField().run_validation(data.get("receiver_email"))
            send_test_email(GraphEmailBackend(config, fresh=True), graph_sender(config), recipient)
            return Response({"message": "Microsoft accepted the test message."})

        # A token confirms the application identity, not Exchange mailbox delegation.
        access_token(config, fresh=True)
        if action == "check":
            return Response({"message": "Microsoft Entra accepted the credentials."})

        with transaction.atomic():
            Instance.objects.select_for_update().first()
            # Do not publish a key that was replaced or disabled during authentication.
            if credential(sender["fingerprint"]) != (key, current):
                raise MailError("Settings changed during authentication. Reload and try again.")
            skip_disabled_backlog()
            save_config(ACTIVE, config)
            if key == PENDING:
                save_config(PENDING, None)
            clear_smtp()
        for path in ("/api/instances/configurations/", "/api/instances/"):
            invalidate_cache_directly(path=path, user=False)
        return state()
