# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from plane.authentication.email_verification import (
    SEND_LIMIT,
    _challenge_key,
    forget_browsers,
    issue_code,
    read_challenge,
    trusted_generation,
    verify_code,
)
from plane.authentication.rate_limit import MAGIC_CODE_FAILED_ATTEMPT_LIMIT
from plane.authentication.views.app.password_management import generate_password_token
from plane.authentication.views.verification import _login
from plane.db.models import User
from plane.license.api.views.activation import activation_key
from plane.license.models import Instance, InstanceAdmin, InstanceConfiguration
from plane.settings.redis import redis_instance

pytestmark = [pytest.mark.contract, pytest.mark.django_db]
PASSWORD = "Example-test-only!84519"
VERIFY = "/auth/email-verification/"
POLICY = "/api/instances/email-verification/"


def configure(key, value):
    InstanceConfiguration.objects.update_or_create(key=key, defaults={"value": value, "category": "AUTHENTICATION"})


@pytest.fixture
def client():
    return Client(HTTP_USER_AGENT="Mozilla/5.0")


@pytest.fixture
def account(settings):
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": uuid4().hex}}
    settings.APP_BASE_URL = settings.WEB_URL = "https://plane.example.org"
    settings.SKIP_ENV_VAR = True
    settings.SESSION_COOKIE_SECURE = True
    instance = Instance.objects.create(
        instance_id=str(uuid4()), current_version="test", last_checked_at=timezone.now(), is_setup_done=True
    )
    configure("EMAIL_HOST", "smtp.example.org")
    configure("ENABLE_EMAIL_PASSWORD", "1")
    configure("ENABLE_MAGIC_LINK_LOGIN", "0")
    configure("REQUIRE_EMAIL_CODE", "1")
    user = User(email=f"{uuid4().hex}@example.org", username=uuid4().hex)
    user.set_password(PASSWORD)
    user.save()
    InstanceAdmin.objects.create(user=user, instance=instance)
    return user


def password_login(browser, user, path="/auth/sign-in/", **kwargs):
    return browser.post(path, {"email": user.email, "password": PASSWORD, "next_path": "/team/issues/", **kwargs})


def post_verification(browser, path, fields):
    form = browser.get(path)
    form_id = form.context["form_id"] or ""
    if form.status_code == 200:
        assert f'name="form_id" value="{form_id}"'.encode() in form.content
    return browser.post(path, {**fields, "form_id": form_id})


def last_code():
    message = mail.outbox[-1]
    code = re.search(r"\b\d{6}\b", message.body).group()
    assert code not in message.subject
    return code


def test_password_does_not_log_in_or_accept_invitations_before_code(client, account):
    with patch("plane.authentication.utils.user_auth_workflow.process_workspace_project_invitations") as accept:
        assert password_login(client, account).url == VERIFY
        assert settings.SESSION_COOKIE_NAME not in client.cookies
        account.refresh_from_db()
        assert account.last_login_time is None
        accept.assert_not_called()
        assert len(mail.outbox) == 1 and mail.outbox[0].to == [account.email]
        page = client.get(VERIFY)
        assert page.status_code == 200 and b"Trust this browser" in page.content
        assert last_code().encode() not in page.content
        response = post_verification(client, VERIFY, {"code": last_code()})
        assert response.url == "https://plane.example.org/?next_path=/team/issues/"
        assert client.session[SESSION_KEY] == str(account.pk)
        accept.assert_called_once_with(user=account)


def test_trust_defaults_off_and_only_skips_code_after_correct_password(client, account):
    assert password_login(client, account).url == VERIFY
    assert post_verification(client, VERIFY, {"code": last_code()}).status_code == 302
    client.post("/auth/sign-out/")
    assert password_login(client, account).url == VERIFY
    assert len(mail.outbox) == 2
    response = post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"})
    cookie = response.cookies["plane_trusted_browser"]
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Lax" and cookie["max-age"]
    client.post("/auth/sign-out/")
    assert "AUTHENTICATION_FAILED" in password_login(client, account, password="wrong").url
    assert SESSION_KEY not in client.session
    assert password_login(client, account).url != VERIFY
    assert client.session[SESSION_KEY] == str(account.pk)
    assert len(mail.outbox) == 2
    assert password_login(Client(), account).url == VERIFY
    assert client.post("/auth/forget-trusted-browsers/").status_code == 204
    client.post("/auth/sign-out/")
    assert password_login(client, account).url == VERIFY


def test_disabled_policy_keeps_password_login_without_email(client, account):
    configure("REQUIRE_EMAIL_CODE", "0")
    assert password_login(client, account).url != VERIFY
    assert client.session[SESSION_KEY] == str(account.pk)
    assert not mail.outbox


@pytest.fixture
def admin_session(client, account):
    client.force_login(account)
    client.cookies[settings.ADMIN_SESSION_COOKIE_NAME] = client.cookies[settings.SESSION_COOKIE_NAME].value
    del client.cookies[settings.SESSION_COOKIE_NAME]
    return client


def test_policy_is_admin_only(admin_session, account):
    assert Client().post(POLICY, {"action": "send"}).status_code == 401
    InstanceAdmin.objects.filter(user=account).delete()
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 403
    assert not mail.outbox


def test_policy_requires_admin_mailbox_confirmation_and_protects_prerequisites(admin_session, account):
    configure("REQUIRE_EMAIL_CODE", "0")
    config = "/api/instances/configurations/"
    assert admin_session.patch(config, {"REQUIRE_EMAIL_CODE": "1"}, content_type="application/json").status_code == 400
    assert admin_session.post(POLICY, {"action": "enable", "code": "123456"}).status_code == 400
    configure("ENABLE_MAGIC_LINK_LOGIN", "1")
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 400
    configure("ENABLE_MAGIC_LINK_LOGIN", "0")
    configure("EMAIL_HOST", "")
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 400
    assert not mail.outbox
    configure("EMAIL_HOST", "smtp.example.org")
    assert admin_session.post(POLICY, {"action": "send", "email": "other@example.org"}).status_code == 200
    assert mail.outbox[-1].to == [account.email]
    code = last_code()
    assert admin_session.post(POLICY, {"action": "enable", "code": "wrong"}).status_code == 400
    assert InstanceConfiguration.objects.get(key="REQUIRE_EMAIL_CODE").value == "0"
    assert admin_session.post(POLICY, {"action": "enable", "code": code}).status_code == 200
    assert InstanceConfiguration.objects.get(key="REQUIRE_EMAIL_CODE").value == "1"
    assert admin_session.post(POLICY, {"action": "disable", "code": code}).status_code == 400
    for changes in ({"ENABLE_MAGIC_LINK_LOGIN": "1"}, {"ENABLE_EMAIL_PASSWORD": "0"}, {"REQUIRE_EMAIL_CODE": "0"}):
        assert admin_session.patch(config, changes, content_type="application/json").status_code == 400
    assert admin_session.delete(config + "disable-email-feature/").status_code == 400
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 200
    assert admin_session.post(POLICY, {"action": "disable", "code": last_code()}).status_code == 200
    assert InstanceConfiguration.objects.get(key="REQUIRE_EMAIL_CODE").value == "0"


def test_setup_must_verify_the_current_delivery_configuration(admin_session):
    configure("REQUIRE_EMAIL_CODE", "0")
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 200
    configure("EMAIL_HOST", "replacement.example.org")
    stale = admin_session.post(POLICY, {"action": "enable", "code": last_code()})
    assert stale.status_code == 400
    assert InstanceConfiguration.objects.get(key="REQUIRE_EMAIL_CODE").value == "0"
    assert admin_session.post(POLICY, {"action": "send"}).status_code == 200
    assert admin_session.post(POLICY, {"action": "enable", "code": last_code()}).status_code == 200


def test_alternate_email_code_login_cannot_replace_second_step(client, account):
    configure("ENABLE_MAGIC_LINK_LOGIN", "1")
    for base in ("/auth/", "/auth/spaces/"):
        with patch("plane.bgtasks.magic_link_code_task.magic_link.delay") as enqueue:
            response = client.post(base + "magic-generate/", {"email": account.email})
            assert response.status_code == 400
            enqueue.assert_not_called()
        assert client.post(base + "email-check/", {"email": "new@example.org"}).json()["status"] == "CREDENTIAL"


def test_delivery_failure_never_admits_unverified_user(client, account):
    with patch("plane.authentication.email_verification.EmailMessage.send", side_effect=OSError("sensitive")):
        response = password_login(client, account)
    assert response.status_code == 400 and b"sensitive" not in response.content
    assert SESSION_KEY not in client.session
    assert client.get(VERIFY).status_code == 400


def test_resends_rotate_code_without_renewing_time_or_attempts(client, account):
    with patch("plane.authentication.email_verification.secrets.randbelow", side_effect=[123456, 12345]):
        assert password_login(client, account).url == VERIFY
        handle = client.cookies["plane_email_challenge"].value
        redis = redis_instance()
        key = _challenge_key(handle)
        deadline = redis.pexpiretime(key)
        assert PASSWORD.encode() not in redis.get(key)
        for _ in range(MAGIC_CODE_FAILED_ATTEMPT_LIMIT - 1):
            assert post_verification(client, VERIFY, {"code": "wrong"}).status_code == 400
        assert post_verification(client, VERIFY, {"action": "resend"}).status_code == 200
        assert last_code() == "012345"
        assert redis.pexpiretime(key) == deadline
        assert post_verification(client, VERIFY, {"code": "123456"}).status_code == 429
        assert not redis.exists(key)
        assert post_verification(client, VERIFY, {"code": last_code()}).status_code == 400
        assert SESSION_KEY not in client.session


@pytest.mark.parametrize("action", ["resend", "verify"])
def test_stale_tab_cannot_act_on_a_second_sign_in(client, account, action):
    password_login(client, account)
    old_form = client.get(VERIFY)
    second = User.objects.create_user(username=uuid4().hex, email=f"{uuid4().hex}@example.org", password=PASSWORD)
    password_login(client, second)
    code = last_code()
    stale = client.post(
        VERIFY,
        {"form_id": old_form.context["form_id"], "action": action, "code": code, "trust_browser": "1"},
    )
    assert stale.status_code == 400
    assert len(mail.outbox) == 2 and SESSION_KEY not in client.session
    assert "plane_trusted_browser" not in client.cookies
    assert post_verification(client, VERIFY, {"code": code}).status_code == 302
    assert client.session[SESSION_KEY] == str(second.pk)


def test_code_bound_to_browser_and_consumed_once(client, account):
    password_login(client, account)
    code = last_code()
    other = Client(HTTP_USER_AGENT="Mozilla/5.0")
    assert post_verification(other, VERIFY, {"code": code}).status_code == 400
    other.cookies["plane_email_challenge"] = client.cookies["plane_email_challenge"].value
    assert post_verification(client, VERIFY, {"code": code}).status_code == 302
    assert post_verification(other, VERIFY, {"code": code}).status_code == 400
    assert SESSION_KEY not in other.session


@pytest.mark.parametrize("event", ["expired", "password", "email", "disabled", "policy"])
def test_stale_challenge_cannot_create_session(client, account, event):
    assert password_login(client, account).url == VERIFY
    if event == "expired":
        redis_instance().delete(_challenge_key(client.cookies["plane_email_challenge"].value))
    elif event == "password":
        account.set_password("different")
        account.save()
    elif event == "email":
        account.email = "different@example.org"
        account.save()
    elif event == "disabled":
        account.is_active = False
        account.save()
    else:
        configure("REQUIRE_EMAIL_CODE", "0")
        configure("REQUIRE_EMAIL_CODE", "1")
    assert post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"}).status_code == 400
    assert SESSION_KEY not in client.session and "plane_trusted_browser" not in client.cookies


@pytest.mark.parametrize("event", ["password", "email", "policy", "tamper", "other_account"])
def test_trust_is_bound_to_account_and_policy(client, account, event):
    password_login(client, account)
    assert post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"}).status_code == 302
    client.post("/auth/sign-out/")
    if event == "password":
        # A reset even to the same password must invalidate trust.
        account.set_password(PASSWORD)
        account.save()
    elif event == "email":
        account.email = "changed@example.org"
        account.save()
    elif event == "policy":
        configure("REQUIRE_EMAIL_CODE", "0")
        configure("REQUIRE_EMAIL_CODE", "1")
    elif event == "tamper":
        client.cookies["plane_trusted_browser"] = client.cookies["plane_trusted_browser"].value + "x"
    else:
        account = User.objects.create_user(username=uuid4().hex, email="other@example.org", password=PASSWORD)
    assert password_login(client, account).url == VERIFY
    assert SESSION_KEY not in client.session
    assert len(mail.outbox) == 2


def test_space_and_admin_have_separate_trust_and_sessions(client, account):
    space = "/auth/spaces/email-verification/"
    admin = "/api/instances/admins/email-verification/"
    assert password_login(client, account, "/auth/spaces/sign-in/").url == space
    assert post_verification(client, VERIFY, {"code": last_code()}).status_code == 400
    assert post_verification(client, space, {"code": last_code(), "trust_browser": "1"}).url.endswith(
        "/spaces/team/issues/"
    )
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies
    assert password_login(client, account, "/api/instances/admins/sign-in/").url == admin
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies
    response = post_verification(client, admin, {"code": last_code(), "trust_browser": "1"})
    assert response.url.endswith("/god-mode/general/")
    assert (
        response.cookies[settings.ADMIN_SESSION_COOKIE_NAME].value != client.cookies[settings.SESSION_COOKIE_NAME].value
    )
    client.post("/api/instances/admins/sign-out/")
    assert password_login(client, account, "/api/instances/admins/sign-in/").url.endswith("/god-mode/general/")
    assert len(mail.outbox) == 2


def test_admin_role_is_rechecked_before_verification(client, account):
    url = password_login(client, account, "/api/instances/admins/sign-in/").url
    InstanceAdmin.objects.filter(user=account).delete()
    assert post_verification(client, url, {"code": last_code()}).status_code == 400
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies


@pytest.mark.parametrize("correct", [True, False])
def test_concurrent_verification_is_atomic(client, account, correct):
    password_login(client, account)
    handle = client.cookies["plane_email_challenge"].value
    data = read_challenge(handle, "app")
    submissions = MAGIC_CODE_FAILED_ATTEMPT_LIMIT
    start = Barrier(submissions)
    code = last_code() if correct else "invalid"

    def submit(_):
        start.wait()
        return verify_code(handle, data, code)

    with ThreadPoolExecutor(max_workers=submissions) as pool:
        results = list(pool.map(submit, range(submissions)))
    assert results.count("valid" if correct else "limited") == 1
    assert results.count("expired" if correct else "invalid") == submissions - 1
    assert not read_challenge(handle, "app")


@pytest.mark.parametrize("base", ["/auth/", "/auth/spaces/"])
def test_signup_does_not_create_account_before_verification(client, account, base):
    email = f"new-{uuid4().hex}@example.org"
    url = base + "email-verification/"
    result = client.post(base + "sign-up/", {"email": email, "password": PASSWORD})
    assert result.url == url
    assert not User.objects.filter(email=email).exists()
    assert SESSION_KEY not in client.session
    assert post_verification(client, url, {"code": last_code()}).status_code == 302
    user = User.objects.get(email=email)
    assert user.is_email_verified and user.check_password(PASSWORD)
    assert client.session[SESSION_KEY] == str(user.pk)


def test_csrf_required_for_confirmation_and_revocation(account):
    browser = Client(enforce_csrf_checks=True, HTTP_USER_AGENT="Mozilla/5.0")
    token = browser.get("/auth/get-csrf-token/").json()["csrf_token"]
    assert password_login(browser, account, csrfmiddlewaretoken=token).url == VERIFY
    assert post_verification(browser, VERIFY, {"code": last_code()}).status_code == 403
    assert SESSION_KEY not in browser.session
    verify = post_verification(
        browser, VERIFY, {"csrfmiddlewaretoken": token, "code": last_code(), "trust_browser": "1"}
    )
    assert verify.status_code == 302
    assert browser.post("/auth/forget-trusted-browsers/", {"csrfmiddlewaretoken": token}).status_code == 403
    token = browser.get("/auth/get-csrf-token/").json()["csrf_token"]
    browser.post("/auth/sign-out/", {"csrfmiddlewaretoken": token})
    assert password_login(browser, account, csrfmiddlewaretoken=token).url != VERIFY
    assert browser.session[SESSION_KEY] == str(account.pk)
    assert len(mail.outbox) == 1


def test_revocation_during_trusted_login_cannot_recreate_trust(client, account):
    password_login(client, account)
    post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"})
    client.post("/auth/sign-out/")

    def revoke(*args, **kwargs):
        forget_browsers(account)
        return _login(*args, **kwargs)

    with patch("plane.authentication.views.verification._login", side_effect=revoke):
        assert password_login(client, account).url != VERIFY
    client.post("/auth/sign-out/")
    assert password_login(client, account).url == VERIFY


def test_recovery_link_does_not_log_in_or_keep_trust(client, account):
    password_login(client, account)
    post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"})
    client.post("/auth/sign-out/")
    account.refresh_from_db()
    uid, token = generate_password_token(account)
    new_password = "Updated!testPassword42-Different"
    response = client.post(f"/auth/reset-password/{uid}/{token}/", {"password": new_password})
    assert "success=True" in response.url and SESSION_KEY not in client.session
    assert password_login(client, account, password=new_password).url == VERIFY
    assert len(mail.outbox) == 2


def test_browser_trust_survives_startup_cache_clear(client, account):
    password_login(client, account)
    post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"})
    client.post("/auth/sign-out/")
    # Both API entrypoints run clear_cache. The fixture isolates this in a per-test LocMemCache.
    cache.clear()
    assert password_login(client, account).url != VERIFY
    assert client.session[SESSION_KEY] == str(account.pk)
    assert len(mail.outbox) == 1


def test_api_startup_preserves_pending_sign_in_and_activation_cooldown(client, account, settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": settings.REDIS_URL,
            "KEY_PREFIX": uuid4().hex,
        }
    }
    assert password_login(client, account).url == VERIFY
    key = activation_key(account)
    cache.set(key, True, settings.PASSWORD_RESET_TIMEOUT)
    cache.set("/api/instances/", "old response")
    try:
        # A database-wide flush would affect unrelated keys even with a test prefix.
        with patch.object(cache, "clear") as flush:
            call_command("clear_cache")
            flush.assert_not_called()
        assert cache.get("/api/instances/") is None
        assert cache.get(key) is True
        post_verification(client, VERIFY, {"code": last_code()})
        assert client.session[SESSION_KEY] == str(account.pk)
    finally:
        cache.delete_many([key, "/api/instances/"])


def test_trusted_login_rechecks_password_after_concurrent_reset(client, account):
    password_login(client, account)
    post_verification(client, VERIFY, {"code": last_code(), "trust_browser": "1"})
    client.post("/auth/sign-out/")

    def change_password(*args):
        generation = trusted_generation(*args)
        account.set_password("New example password")
        account.save(update_fields=["password"])
        return generation

    with patch("plane.authentication.views.verification.trusted_generation", side_effect=change_password):
        response = password_login(client, account)
    assert response.status_code == 400
    assert SESSION_KEY not in client.session
    account.refresh_from_db()
    assert account.check_password("New example password")


def test_resend_limit_does_not_hide_entry_for_latest_code(client, account):
    password_login(client, account)
    for _ in range(SEND_LIMIT - 1):
        assert post_verification(client, VERIFY, {"action": "resend"}).status_code == 200
    response = post_verification(client, VERIFY, {"action": "resend", "trust_browser": "1"})
    assert response.status_code == 429 and b'name="code"' in response.content
    assert len(mail.outbox) == SEND_LIMIT
    assert post_verification(client, VERIFY, {"code": last_code()}).status_code == 302
    assert client.session[SESSION_KEY] == str(account.pk)


@pytest.mark.parametrize("late_failure", [True, False])
def test_late_delivery_does_not_cancel_newer_resend(client, account, late_failure):
    password_login(client, account)
    handle = client.cookies["plane_email_challenge"].value

    def send_again():
        with patch("plane.authentication.email_verification.EmailMessage.send", return_value=1):
            issue_code(read_challenge(handle, "app"), handle)
        if late_failure:
            raise OSError("the previous delivery failed")
        return 1

    with (
        patch("plane.authentication.email_verification.secrets.randbelow", side_effect=[111111, 222222]),
        patch("plane.authentication.email_verification.EmailMessage.send", side_effect=send_again),
    ):
        response = post_verification(client, VERIFY, {"action": "resend"})
        assert response.status_code == (400 if late_failure else 200)
    assert post_verification(client, VERIFY, {"code": "222222"}).status_code == 302
    assert client.session[SESSION_KEY] == str(account.pk)


def test_failed_resend_keeps_delivered_code_and_original_expiry(client, account):
    password_login(client, account)
    old_code = last_code()
    key = _challenge_key(client.cookies["plane_email_challenge"].value)
    deadline = redis_instance().pexpiretime(key)
    with patch("plane.authentication.email_verification.EmailMessage.send", return_value=0):
        response = post_verification(client, VERIFY, {"action": "resend", "trust_browser": "1"})
    assert response.status_code == 400
    assert b'name="code"' in response.content and b"previous code" in response.content
    assert redis_instance().pexpiretime(key) == deadline
    assert post_verification(client, VERIFY, {"code": old_code}).status_code == 302
    assert client.session[SESSION_KEY] == str(account.pk)


def test_failed_resend_cannot_restore_an_expired_challenge(client, account):
    password_login(client, account)
    key = _challenge_key(client.cookies["plane_email_challenge"].value)

    def expire_during_delivery():
        redis_instance().delete(key)
        raise OSError("delivery failed")

    with patch("plane.authentication.email_verification.EmailMessage.send", side_effect=expire_during_delivery):
        response = post_verification(client, VERIFY, {"action": "resend"})
    assert response.status_code == 400
    assert not redis_instance().exists(key)
    assert b'name="code"' not in response.content
    assert SESSION_KEY not in client.session


def test_delivered_code_is_usable_while_a_resend_is_in_flight(client, account):
    password_login(client, account)
    previous = last_code()
    handle = client.cookies["plane_email_challenge"].value
    results = []

    def delayed_delivery():
        results.append(verify_code(handle, read_challenge(handle, "app"), previous))
        return 1

    with patch("plane.authentication.email_verification.EmailMessage.send", side_effect=delayed_delivery):
        post_verification(client, VERIFY, {"action": "resend"})
    assert results == ["valid"]
    assert read_challenge(handle, "app") is None
