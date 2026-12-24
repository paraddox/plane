# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Python imports
from email.utils import parseaddr
from smtplib import (
    SMTPAuthenticationError,
    SMTPConnectError,
    SMTPRecipientsRefused,
    SMTPSenderRefused,
    SMTPServerDisconnected,
)

# Django imports
from django.core.mail import BadHeaderError, EmailMultiAlternatives
from django.db import transaction
from django.db.models import Case, When, Value
from django.conf import settings
from django.utils import timezone

# Third party imports
from rest_framework import serializers, status
from rest_framework.response import Response

# Module imports
from .base import BaseAPIView
from plane.authentication.email_verification import POLICY_KEY, policy_version
from plane.db.models import EmailNotificationLog
from plane.license.api.permissions import InstanceAdminPermission
from plane.license.models import Instance, InstanceConfiguration
from plane.license.api.serializers import InstanceConfigurationSerializer
from plane.license.utils.encryption import encrypt_data
from plane.license.utils.instance_value import get_configuration_value
from plane.utils.cache import cache_response, invalidate_cache
from plane.utils.instance_config_variables.core import smtp_config_variables
from plane.license.utils.mail import email_connection, is_email_configured
from plane.license.utils.microsoft365 import ACTIVE, PRIVATE_KEYS, MailError

SMTP_KEYS = {item["key"] for item in smtp_config_variables}


def skip_disabled_backlog():
    # Earlier versions recorded notifications even without a sender. Never replay those on first setup.
    if not is_email_configured():
        EmailNotificationLog.objects.filter(processed_at__isnull=True).update(processed_at=timezone.now())


def clear_smtp():
    # An absent host row falls back to the environment, even in admin-managed mode.
    InstanceConfiguration.all_objects.update_or_create(
        key="EMAIL_HOST", defaults={"category": "SMTP", "value": "", "deleted_at": None}
    )
    InstanceConfiguration.objects.filter(
        key__in=("EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD", "ENABLE_SMTP", "EMAIL_PORT", "EMAIL_FROM")
    ).update(value=Case(When(key="ENABLE_SMTP", then=Value("0")), default=Value("")))


def validate_smtp(data):
    if not settings.SKIP_ENV_VAR:
        raise serializers.ValidationError({"error": "Email is managed by environment variables."})
    if data.get("ENABLE_SMTP") != "1":
        raise serializers.ValidationError({"error": "Explicitly enable SMTP to save its settings."})
    for field in ("EMAIL_HOST", "EMAIL_FROM"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip() or "\r" in value or "\n" in value:
            raise serializers.ValidationError({"error": "A valid SMTP host and sender are required."})
    # SMTP also accepts a display name, e.g. Plane <sender@example.org>.
    serializers.EmailField().run_validation(parseaddr(data["EMAIL_FROM"])[1])
    port = serializers.IntegerField(min_value=1, max_value=65535).run_validation(data.get("EMAIL_PORT"))
    for field in ("EMAIL_USE_TLS", "EMAIL_USE_SSL"):
        if field in data:
            serializers.ChoiceField(choices=["0", "1"]).run_validation(data[field])
    tls, ssl = get_configuration_value(
        [{"key": "EMAIL_USE_TLS", "default": "1"}, {"key": "EMAIL_USE_SSL", "default": "0"}]
    )
    if str(data.get("EMAIL_USE_TLS", tls)).strip() == "1" and str(data.get("EMAIL_USE_SSL", ssl)).strip() == "1":
        raise serializers.ValidationError({"error": "Choose either TLS or SSL, not both."})
    return port


def send_test_email(connection, sender, receiver):
    msg = EmailMultiAlternatives(
        subject="Email Notification from Plane",
        body="This is a sample email notification sent from Plane application.",
        from_email=sender,
        to=[receiver],
        connection=connection,
    )
    if msg.send(fail_silently=False) != 1:
        raise MailError("The provider did not accept the test message.")


class InstanceConfigurationEndpoint(BaseAPIView):
    permission_classes = [InstanceAdminPermission]

    @cache_response(60 * 60 * 2, user=False)
    def get(self, request):
        instance_configurations = InstanceConfiguration.objects.exclude(key__in=PRIVATE_KEYS)
        serializer = InstanceConfigurationSerializer(instance_configurations, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @invalidate_cache(path="/api/instances/configurations/", user=False)
    @invalidate_cache(path="/api/instances/", user=False)
    @transaction.atomic
    def patch(self, request):
        if any(key in request.data for key in PRIVATE_KEYS):
            return Response({"error": "Use the Microsoft 365 email settings."}, status=status.HTTP_400_BAD_REQUEST)
        data = request.data.copy()
        if POLICY_KEY in data:
            raise serializers.ValidationError({"error": "Confirm the change in two-step verification settings."})
        if "ENABLE_EMAIL_PASSWORD" in data or "ENABLE_MAGIC_LINK_LOGIN" in data:
            Instance.objects.select_for_update().first()
            if policy_version() and (
                data.get("ENABLE_EMAIL_PASSWORD", "1") != "1" or data.get("ENABLE_MAGIC_LINK_LOGIN", "0") != "0"
            ):
                raise serializers.ValidationError({"error": "Turn off email two-step verification first."})
        smtp_fields = SMTP_KEYS.intersection(data)
        configurations = InstanceConfiguration.objects.filter(key__in=data.keys())
        if smtp_fields:
            Instance.objects.select_for_update().first()
            data["EMAIL_PORT"] = validate_smtp(data)
            if not smtp_fields.issubset({row.key for row in configurations}):
                raise serializers.ValidationError(
                    {"error": "SMTP configuration is incomplete. Run configure_instance."}
                )
            skip_disabled_backlog()
            InstanceConfiguration.objects.filter(key=ACTIVE).update(value="")

        bulk_configurations = []
        for configuration in configurations:
            raw_value = data[configuration.key]
            value = "" if raw_value is None else str(raw_value).strip()
            if configuration.is_encrypted:
                configuration.value = encrypt_data(value)
                if configuration.key in smtp_fields and value and not configuration.value:
                    raise serializers.ValidationError({"error": "Unable to protect the SMTP credential."})
            else:
                configuration.value = value
            bulk_configurations.append(configuration)

        InstanceConfiguration.objects.bulk_update(bulk_configurations, ["value"], batch_size=100)

        serializer = InstanceConfigurationSerializer(configurations, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class DisableEmailFeatureEndpoint(BaseAPIView):
    permission_classes = [InstanceAdminPermission]

    @invalidate_cache(path="/api/instances/configurations/", user=False)
    @invalidate_cache(path="/api/instances/", user=False)
    @transaction.atomic
    def delete(self, request):
        if not settings.SKIP_ENV_VAR:
            return Response({"error": "Email is managed by environment variables."}, status=status.HTTP_400_BAD_REQUEST)
        Instance.objects.select_for_update().first()
        if policy_version():
            return Response({"error": "Turn off email two-step verification first."}, status=400)
        clear_smtp()
        InstanceConfiguration.objects.filter(key__in=PRIVATE_KEYS).update(value="")
        return Response(status=status.HTTP_200_OK)


class EmailCredentialCheckEndpoint(BaseAPIView):
    def post(self, request):
        receiver_email = serializers.EmailField().run_validation(request.data.get("receiver_email"))
        try:
            connection, sender = email_connection()
            send_test_email(connection, sender, receiver_email)
            return Response({"message": "Test message accepted."})
        except MailError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except BadHeaderError:
            return Response({"error": "Invalid email header."}, status=status.HTTP_400_BAD_REQUEST)
        except SMTPAuthenticationError:
            return Response(
                {"error": "Invalid credentials provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except SMTPConnectError:
            return Response(
                {"error": "Could not connect with the SMTP server."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except SMTPSenderRefused:
            return Response(
                {"error": "From address is invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except SMTPServerDisconnected:
            return Response(
                {"error": "SMTP server disconnected unexpectedly."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except SMTPRecipientsRefused:
            return Response(
                {"error": "All recipient addresses were refused."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except TimeoutError:
            return Response(
                {"error": "Timeout error while trying to connect to the SMTP server."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ConnectionError:
            return Response(
                {"error": "Network connection error. Please check your internet connection."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception:
            return Response(
                {"error": "Could not send email. Please check your configuration"},
                status=status.HTTP_400_BAD_REQUEST,
            )
