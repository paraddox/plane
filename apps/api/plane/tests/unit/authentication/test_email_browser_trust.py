# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from time import time
from unittest.mock import patch

import pytest
from django.http import HttpResponse

from plane.authentication.email_verification import TRUST_LIFETIME, trust_browser, trusted_generation

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


def test_browser_trust_renews_but_the_old_signature_still_expires(rf, create_user):
    now = int(time())
    old = rf.get("/auth/sign-in/")
    renewed = rf.get("/auth/sign-in/")
    name = "plane_trusted_browser"
    with patch("django.core.signing.time.time", return_value=now):
        response = HttpResponse()
        trust_browser(response, create_user, "app", "version")
        old.COOKIES[name] = response.cookies[name].value

    with patch("django.core.signing.time.time", return_value=now + TRUST_LIFETIME - 1):
        generation = trusted_generation(old, create_user, "app", "version")
        assert generation is not None
        response = HttpResponse()
        trust_browser(response, create_user, "app", "version", generation=generation)
        renewed.COOKIES[name] = response.cookies[name].value

    with patch("django.core.signing.time.time", return_value=now + TRUST_LIFETIME + 1):
        assert trusted_generation(old, create_user, "app", "version") is None
        assert trusted_generation(renewed, create_user, "app", "version") == generation


def test_renaming_a_member_cookie_cannot_establish_admin_trust(rf, create_user):
    response = HttpResponse()
    trust_browser(response, create_user, "app", "version")
    admin = rf.get("/api/instances/admins/sign-in/")
    admin.COOKIES["plane_trusted_admin_browser"] = response.cookies["plane_trusted_browser"].value
    assert trusted_generation(admin, create_user, "admin", "version") is None
