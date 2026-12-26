# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import pytest
import requests
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from plane.license.models import Instance


@pytest.mark.smoke
class TestAuthSmoke:
    """Smoke tests for authentication endpoints"""

    @pytest.mark.django_db
    def test_login_endpoint_available(self, plane_server, create_user, user_data):
        """Submit the browser form against the live server and verify the resulting session."""
        Instance.objects.create(
            instance_id="login-smoke",
            current_version="test",
            is_setup_done=True,
            last_checked_at=timezone.now(),
        )
        url = f"{plane_server.url}{reverse('sign-in')}"
        with requests.Session() as browser:
            csrf = browser.get(f"{plane_server.url}{reverse('get_csrf_token')}")
            csrf.raise_for_status()
            browser.headers.update({"X-CSRFToken": csrf.json()["csrf_token"]})
            response = browser.post(
                url, data={"email": user_data["email"], "password": "wrong-password"}, allow_redirects=False
            )
            assert response.status_code == 302
            assert "error_code=" in response.headers["Location"]
            assert settings.SESSION_COOKIE_NAME not in browser.cookies

            response = browser.post(
                url, data={"email": user_data["email"], "password": user_data["password"]}, allow_redirects=False
            )
            assert response.status_code == 302
            assert "error_code=" not in response.headers["Location"]
            assert settings.SESSION_COOKIE_NAME in browser.cookies
            me = browser.get(f"{plane_server.url}/api/users/me/")
            assert me.status_code == 200
            assert me.json()["id"] == str(create_user.pk)


@pytest.mark.smoke
class TestHealthCheckSmoke:
    """Smoke test for health check endpoint"""

    def test_healthcheck_endpoint(self, plane_server):
        """Test that the health check endpoint is available and responds correctly"""
        # Make a request to the health check endpoint
        response = requests.get(f"{plane_server.url}/")

        # Should be OK
        assert response.status_code == 200, "Health check endpoint should return 200 OK"
