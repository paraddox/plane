# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.conf import settings
from rest_framework import serializers


def validate_attachment_size(value):
    """Reject invalid declarations before creating an asset or signing an upload."""
    field = serializers.IntegerField(min_value=1, max_value=settings.ATTACHMENT_SIZE_LIMIT)
    try:
        return field.run_validation(value)
    except serializers.ValidationError as exc:
        raise serializers.ValidationError({"size": exc.detail}) from exc
