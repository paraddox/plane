# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import base64
import io
import json
import re
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import requests
from celery.exceptions import Retry
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail, signing
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from django.utils.http import base36_to_int
from freezegun import freeze_time
from rest_framework.test import APIClient

from plane.bgtasks.analytic_plot_export import send_export_email
from plane.bgtasks.email_notification_task import send_email_notification, stack_email_notification
from plane.bgtasks.forgot_password_task import forgot_password
from plane.bgtasks.magic_link_code_task import magic_link
from plane.bgtasks.notification_task import notifications
from plane.bgtasks.workspace_invitation_task import workspace_invitation
from plane.db.models import (
    Issue,
    IssueActivity,
    IssueSubscriber,
    Notification,
    State,
    WorkspaceMemberInvite,
    EmailNotificationLog,
    Profile,
    Project,
    ProjectMember,
    User,
    WorkspaceMember,
)
from plane.db.models.project import ROLE
from plane.license.models import Instance, InstanceAdmin, InstanceConfiguration
from plane.license.utils import microsoft365
from plane.license.utils.mail import email_connection, is_email_configured

pytestmark = pytest.mark.django_db
BASE = "/api/instances/"
GRAPH = BASE + "email/microsoft365/"
ACTIVATIONS = BASE + "email/activations/"
CONFIG = BASE + "configurations/"


@pytest.fixture
def admin(create_user, session_client, settings, monkeypatch):
    settings.APP_BASE_URL = "https://plane.example.org"
    settings.SKIP_ENV_VAR = True
    monkeypatch.setenv("SECRET_KEY", settings.SECRET_KEY)
    monkeypatch.delenv("EMAIL_HOST", raising=False)
    instance = Instance.objects.create(
        instance_id=str(uuid4()), current_version="test", last_checked_at=timezone.now(), is_setup_done=True
    )
    InstanceAdmin.objects.create(user=create_user, instance=instance)
    for name in (
        "EMAIL_HOST",
        "EMAIL_FROM",
        "EMAIL_HOST_PASSWORD",
        "EMAIL_PORT",
        "ENABLE_SMTP",
        "EMAIL_USE_TLS",
        "EMAIL_USE_SSL",
    ):
        InstanceConfiguration.objects.update_or_create(key=name, defaults={"category": "SMTP", "value": ""})
    return session_client


@pytest.fixture
def sender(admin):
    response = admin.post(
        GRAPH,
        {"action": "generate", "expires_on": (timezone.now().date() + timedelta(days=1)).isoformat()},
        format="json",
    )
    assert response.status_code == 200, response.content
    pending = response.json()["pending"]
    assert "private_key" not in pending and "BEGIN CERTIFICATE" in pending["certificate"]
    return {
        "tenant_id": str(uuid4()),
        "client_id": str(uuid4()),
        "sender": "plane@example.org",
        "sender_name": "Plane",
        "fingerprint": pending["fingerprint"],
    }


@pytest.fixture
def provider(monkeypatch, sender):
    # Exercise the real certificate signing, client credentials grant and MSAL cache offline.
    tokens, messages = [], []
    authority = "https://login.microsoftonline.com/" + sender["tenant_id"]
    endpoint = authority + "/oauth2/v2.0/token"

    def request(session, method, url, **kwargs):
        if url == authority + "/v2.0/.well-known/openid-configuration":
            data = {"authorization_endpoint": authority + "/oauth2/v2.0/authorize", "token_endpoint": endpoint}
        else:
            assert url == endpoint and method.upper() == "POST"
            form = kwargs["data"]
            assert form["grant_type"] == "client_credentials" and form["client_id"] == sender["client_id"]
            assert form["scope"] == "https://graph.microsoft.com/.default" and form["client_assertion"]
            tokens.append(url)
            data = {"access_token": "synthetic", "token_type": "Bearer", "expires_in": 3600}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(data).encode()
        response.url = url
        return response

    def send(url, *, headers, content, follow_redirects):
        assert url == "https://graph.microsoft.com/v1.0/users/plane@example.org/sendMail"
        assert headers == {"Authorization": "Bearer synthetic", "Content-Type": "text/plain"}
        assert not follow_redirects
        messages.append(BytesParser(policy=policy.default).parsebytes(base64.b64decode(content, validate=True)))
        return httpx.Response(202)

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(httpx, "post", send)
    yield tokens, messages
    microsoft365._cached_client.cache_clear()


def enable(admin, sender):
    response = admin.post(GRAPH, {**sender, "action": "enable"}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["active"]["sender"] == sender["sender"]
    assert "PRIVATE KEY" not in response.content.decode() and response.json()["pending"] is None


def test_settings_are_private_and_restricted_to_admins(admin, sender, provider):
    for url in (GRAPH, ACTIVATIONS, BASE + "email-credentials-check/"):
        assert APIClient().post(url, {}, format="json").status_code in (401, 403)
    assert not is_email_configured()
    result = admin.post(GRAPH, {**sender, "action": "check"}, format="json")
    assert result.status_code == 200, result.content
    assert not is_email_configured()
    assert provider[1] == []
    assert admin.post(GRAPH, {**sender, "action": "test", "receiver_email": "bad"}, format="json").status_code == 400
    assert (
        admin.post(
            GRAPH, {**sender, "action": "test", "receiver_email": "review@example.org"}, format="json"
        ).status_code
        == 200
    )
    assert provider[1][0]["To"] == "review@example.org"
    assert not is_email_configured()
    enable(admin, sender)
    assert len(provider[1]) == 1
    assert admin.get(BASE).json()["config"]["is_smtp_configured"]
    assert admin.get(GRAPH).json()["active"].keys() == {*sender, "certificate", "expires_at"}
    active = InstanceConfiguration.objects.get(key=microsoft365.ACTIVE)
    assert active.is_encrypted and "PRIVATE KEY" not in active.value
    assert not set(microsoft365.PRIVATE_KEYS).intersection(row["key"] for row in admin.get(CONFIG).json())
    assert admin.patch(CONFIG, {microsoft365.ACTIVE: ""}, format="json").status_code == 400
    assert is_email_configured()
    assert admin.delete(CONFIG + "disable-email-feature/").status_code == 200
    assert not is_email_configured()
    with pytest.raises(microsoft365.MailError):
        email_connection()


def test_certificate_requires_a_persistent_instance_key(admin, monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    response = admin.post(
        GRAPH,
        {"action": "generate", "expires_on": (timezone.now().date() + timedelta(days=1)).isoformat()},
        format="json",
    )
    assert response.status_code == 400 and "SECRET_KEY" in response.json()["error"]
    assert not microsoft365.load_config(microsoft365.PENDING)


def test_templates_and_csv_survive_graph_mime(admin, sender, provider):
    enable(admin, sender)
    tokens, messages = provider
    magic_link("user@example.org", "example", "100200")
    forgot_password("User", "user@example.org", "user1", "tok", "https://plane.example.org")
    send_export_email("user@example.org", "example", io.StringIO("example,42\r\n"), 1)
    assert len(messages) == 3
    assert len(tokens) == 2  # separate admin check and one cached worker token
    assert all(m["From"] == "Plane <plane@example.org>" and m["To"] == "user@example.org" for m in messages)
    assert "100200" in messages[0].get_body(("html",)).get_content()
    assert "100200" in messages[0].get_body(("plain",)).get_content()
    assert "token=tok" in messages[1].get_body(("html",)).get_content()
    (file,) = messages[2].iter_attachments()
    assert file.get_filename() == "example-analytics.csv" and "example,42" in file.get_content()


def test_failed_auth_cannot_enable_and_smtp_still_works(admin, sender, provider, monkeypatch):
    monkeypatch.setattr(
        microsoft365.msal.ConfidentialClientApplication,
        "acquire_token_for_client",
        lambda *args, **kwargs: {"error": "example-private-failure"},
    )
    result = admin.post(GRAPH, {**sender, "action": "enable"}, format="json")
    assert result.status_code == 400 and b"example-private-failure" not in result.content
    assert not is_email_configured()
    config = {
        "EMAIL_HOST": "smtp.example.org",
        "EMAIL_PORT": "587",
        "ENABLE_SMTP": "1",
        "EMAIL_FROM": "Plane <smtp@example.org>",
    }
    assert admin.patch(CONFIG, config, format="json").status_code == 200
    assert (
        admin.post(BASE + "email-credentials-check/", {"receiver_email": "test@example.org"}, format="json").status_code
        == 200
    )
    assert mail.outbox[0].from_email == config["EMAIL_FROM"]
    assert provider[1] == []


@pytest.fixture
def roster(workspace):
    user = User(email="employee+tag@example.org", username="recipient")
    user.set_unusable_password()
    user.save()
    Profile.objects.create(user=user)
    project = Project.objects.create(workspace=workspace, name="Test", identifier="TEST")
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=ROLE.MEMBER.value)
    member = ProjectMember.objects.create(workspace=workspace, project=project, member=user, role=ROLE.MEMBER.value)
    receipt = signing.Signer(salt="monday-import.accounts").sign_object(
        {
            "workspace": str(workspace.id),
            "projects": {str(user.id): {str(project.id): ROLE.MEMBER.value}},
            "users": {str(user.id): user.email},
        }
    )
    return user, member, receipt


def test_only_confirmed_activation_issues_fresh_password_link(admin, sender, provider, roster):
    user, _, receipt = roster
    preview = {"action": "preview", "receipt": receipt}
    assert not admin.post(ACTIVATIONS, preview, format="json").json()["can_send"]
    enable(admin, sender)
    result = admin.post(ACTIVATIONS, preview, format="json").json()
    assert result["can_send"] and result["skipped"] == 0
    assert result["recipients"] == [
        {"id": str(user.pk), "name": user.display_name, "email": user.email, "submitted": False}
    ]
    assert provider[1] == []
    send = dict(preview, action="send", user_id=str(user.pk), site=result["site"], confirm_email=user.email)
    issued = timezone.now().replace(microsecond=0)
    with freeze_time(issued):
        assert admin.post(ACTIVATIONS, send, format="json").status_code == 200
    assert admin.post(ACTIVATIONS, send, format="json").status_code == 409
    assert admin.post(ACTIVATIONS, preview, format="json").json()["recipients"][0]["submitted"]
    (message,) = provider[1]
    assert message["To"] == user.email
    url = urlsplit(message.get_body(("plain",)).get_content().splitlines()[-1])
    assert url.netloc == "plane.example.org" and url.path == "/accounts/reset-password/"
    params = parse_qs(url.query)
    assert params["email"] == [user.email]
    token = params["token"][0]
    assert not PasswordResetTokenGenerator().check_token(user, token)
    endpoint = f"/auth/reset-password/{params['uidb64'][0]}/{token}/"
    with freeze_time(issued + timedelta(days=14, seconds=1)):
        assert "INVALID_PASSWORD_TOKEN" in APIClient().post(endpoint, {"password": str(uuid4())}).url
    with freeze_time(issued + timedelta(days=14)):
        assert "sign-in?success=True" in APIClient().post(endpoint, {"password": str(uuid4())}).url
        assert "INVALID_PASSWORD_TOKEN" in APIClient().post(endpoint, {"password": str(uuid4())}).url
    assert admin.post(ACTIVATIONS, preview, format="json").json()["skipped"] == 1
    assert admin.post(ACTIVATIONS, send, format="json").status_code == 400


def test_previously_mailed_activation_only_extends_the_recorded_issue_time(roster, settings):
    from plane.authentication.views.app.password_management import generate_password_token

    user, _, _ = roster
    issued = timezone.now().replace(microsecond=0)
    with freeze_time(issued):
        uid, token = generate_password_token(user)
    with freeze_time(issued + timedelta(seconds=1)):
        _, later_reset = generate_password_token(user)
    key = f"activation-issued:{user.pk}"
    endpoint = f"/auth/reset-password/{uid}/{token}/"
    client = APIClient()
    password = {"password": str(uuid4())}
    assert settings.PASSWORD_RESET_TIMEOUT == 3600
    with freeze_time(issued + timedelta(hours=2)):
        assert "INVALID_PASSWORD_TOKEN" in client.post(endpoint, password).url
        cache.set(key, [base36_to_int(token.split("-")[0])], timeout=settings.ACCOUNT_ACTIVATION_TIMEOUT)
        assert "INVALID_PASSWORD_TOKEN" in client.post(f"/auth/reset-password/{uid}/{later_reset}/", password).url
        assert "INVALID_PASSWORD_TOKEN" in client.post(endpoint[:-1] + "x/", password).url
    with freeze_time(issued + timedelta(days=14, seconds=1)):
        assert "INVALID_PASSWORD_TOKEN" in client.post(endpoint, password).url
    with freeze_time(issued + timedelta(days=14)):
        assert "sign-in?success=True" in client.post(endpoint, password).url
        assert "INVALID_PASSWORD_TOKEN" in client.post(endpoint, password).url
    cache.delete(key)


def test_activation_rechecks_address_site_grants_and_signature(admin, sender, provider, roster, settings):
    enable(admin, sender)
    user, member, receipt = roster
    send = dict(
        action="send", receipt=receipt, user_id=str(user.pk), site=settings.APP_BASE_URL, confirm_email=user.email
    )
    for change in (
        {"receipt": receipt + "!"},
        {"user_id": str(uuid4())},
        {"site": "https://other.example.org"},
        {"confirm_email": "other@example.org"},
    ):
        assert admin.post(ACTIVATIONS, {**send, **change}, format="json").status_code == 400
    settings.APP_BASE_URL = "http://127.0.0.1:18130"
    assert admin.post(ACTIVATIONS, dict(send, site=settings.APP_BASE_URL), format="json").status_code == 400
    settings.APP_BASE_URL = send["site"]
    member.is_active = False
    member.save()
    assert admin.post(ACTIVATIONS, send, format="json").status_code == 400
    assert not provider[1]


def test_notifications_have_disjoint_receipts_per_issue(admin, create_user, sender, provider):
    def queue():
        return EmailNotificationLog.objects.create(
            receiver=create_user, triggered_by=create_user, entity_identifier=uuid4(), entity_name="issue", data={}
        )

    queue()
    with patch("plane.bgtasks.email_notification_task.send_email_notification.delay") as enqueue:
        stack_email_notification()
        enqueue.assert_not_called()
        enable(admin, sender)
        stack_email_notification()
        enqueue.assert_not_called()
        rows = [queue(), queue()]
        stack_email_notification()
    assert {call.kwargs["issue_id"]: call.kwargs["email_notification_ids"] for call in enqueue.call_args_list} == {
        row.entity_identifier: [row.pk] for row in rows
    }


@pytest.mark.parametrize("recorded", [True, False])
def test_description_mention_is_mailed_to_the_mentioned_member(admin, sender, provider, roster, create_user, recorded):
    enable(admin, sender)
    user, member, _ = roster
    project = member.project
    state = State.objects.create(project=project, name="Open", color="#000000")
    issue = Issue.objects.create(project=project, state=state, name="Mention")
    html = f'<mention-component entity_name="user_mention" entity_identifier="{user.pk}"></mention-component>'
    if recorded:
        IssueActivity.objects.create(
            project=project, issue=issue, actor=create_user, field="description", new_value=html
        )
    notifications(
        type="issue.activity.updated",
        issue_id=str(issue.pk),
        project_id=str(project.pk),
        actor_id=str(create_user.pk),
        subscriber=True,
        issue_activities_created=json.dumps(
            [{"field": "description", "new_value": html, "created_at": timezone.now().isoformat()}]
        ),
        requested_data=json.dumps({"description_html": html}),
        current_instance="{}",
    )
    assert Notification.objects.get(entity_identifier=issue.pk).receiver_id == user.pk
    assert EmailNotificationLog.objects.get(entity_identifier=issue.pk).receiver_id == user.pk


@pytest.mark.parametrize("field", ["comment", "state"])
def test_general_property_mail_does_not_override_opt_out(admin, sender, provider, roster, create_user, field):
    enable(admin, sender)
    user, member, _ = roster
    project = member.project
    state = State.objects.create(project=project, name="Open", color="#000000")
    issue = Issue.objects.create(project=project, state=state, name="Preferences")
    IssueSubscriber.objects.create(project=project, issue=issue, subscriber=user)
    assert user.notification_preferences.update(comment=False, state_change=False, property_change=True) == 1
    notifications(
        type="issue.activity.updated",
        issue_id=str(issue.pk),
        project_id=str(project.pk),
        actor_id=str(create_user.pk),
        subscriber=False,
        issue_activities_created=json.dumps(
            [{"issue_detail": {"id": str(issue.pk)}, "field": field, "new_identifier": str(state.pk), "comment": ""}]
        ),
        requested_data="{}",
        current_instance="{}",
    )
    assert Notification.objects.get(entity_identifier=issue.pk).receiver_id == user.pk
    assert not EmailNotificationLog.objects.filter(entity_identifier=issue.pk).exists()


def test_certificate_rotation_preserves_active_mail_until_explicit_switch(admin, sender, provider):
    enable(admin, sender)

    def generate(days):
        return admin.post(
            GRAPH,
            {"action": "generate", "expires_on": (timezone.now().date() + timedelta(days=days)).isoformat()},
            format="json",
        )

    assert generate(0).status_code == 400
    old_pending = generate(2).json()["pending"]
    state = generate(3).json()
    assert state["active"]["fingerprint"] == sender["fingerprint"]
    assert (
        admin.post(
            GRAPH, {**sender, "action": "enable", "fingerprint": old_pending["fingerprint"]}, format="json"
        ).status_code
        == 400
    )
    assert is_email_configured()
    new_sender = {**sender, "fingerprint": state["pending"]["fingerprint"]}
    enable(admin, new_sender)
    assert admin.post(GRAPH, {**sender, "action": "check"}, format="json").status_code == 400
    assert provider[1] == []
    active = microsoft365.load_config()
    active["expires_at"] = (timezone.now() - timedelta(seconds=1)).isoformat()
    microsoft365.save_config(microsoft365.ACTIVE, active)
    assert not is_email_configured()
    with pytest.raises(microsoft365.MailError, match="expired"):
        email_connection()


@pytest.mark.parametrize(
    ("code", "message"), [(403, "Mail.Send"), (404, "mailbox"), (429, "throttling"), (500, "HTTP 500")]
)
def test_failed_graph_delivery_is_not_reported_as_sent(admin, sender, provider, code, message):
    with patch.object(httpx, "post", return_value=httpx.Response(code, text="sensitive-error")):
        result = admin.post(GRAPH, {**sender, "action": "test", "receiver_email": "user@example.org"}, format="json")
    assert result.status_code == 400 and message in result.json()["error"]
    assert b"sensitive-error" not in result.content
    assert not is_email_configured() and not mail.outbox


def test_switching_providers_never_falls_back_to_old_credentials(admin, sender, provider):
    smtp = {"EMAIL_HOST": "smtp.example.org", "EMAIL_PORT": "587", "ENABLE_SMTP": "1", "EMAIL_FROM": "smtp@example.org"}
    assert admin.patch(CONFIG, smtp, format="json").status_code == 200
    assert email_connection()[1] == smtp["EMAIL_FROM"]
    enable(admin, sender)
    assert not InstanceConfiguration.objects.get(key="EMAIL_HOST").value
    assert admin.patch(CONFIG, {**smtp, "EMAIL_HOST": None}, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)
    assert admin.patch(CONFIG, smtp, format="json").status_code == 200
    assert not microsoft365.load_config()
    assert email_connection()[1] == smtp["EMAIL_FROM"]
    assert provider[1] == []


def test_smtp_cannot_implicitly_enable_or_replace_graph_with_invalid_settings(admin, sender, provider):
    smtp = {"EMAIL_HOST": "smtp.example.org", "EMAIL_PORT": "587", "EMAIL_FROM": "mail@example.org"}
    assert admin.patch(CONFIG, smtp, format="json").status_code == 400
    assert not is_email_configured()
    enable(admin, sender)
    smtp["ENABLE_SMTP"] = "1"
    assert admin.patch(CONFIG, {**smtp, "EMAIL_FROM": "invalid"}, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)
    invalid = {**smtp, "EMAIL_USE_TLS": "1", "EMAIL_USE_SSL": "1"}
    assert admin.patch(CONFIG, invalid, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)
    assert admin.patch(CONFIG, {**smtp, "EMAIL_USE_TLS": True}, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)
    InstanceConfiguration.objects.filter(key="EMAIL_HOST_PASSWORD").update(is_encrypted=True)
    with patch("plane.license.api.views.configuration.encrypt_data", return_value=""):
        assert admin.patch(CONFIG, {**smtp, "EMAIL_HOST_PASSWORD": "test"}, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)
    InstanceConfiguration.objects.filter(key="EMAIL_PORT").delete()
    assert admin.patch(CONFIG, smtp, format="json").status_code == 400
    assert isinstance(email_connection()[0], microsoft365.GraphEmailBackend)


def test_environment_delivery_cannot_be_disabled_or_overwritten_from_admin(
    admin, sender, provider, settings, monkeypatch
):
    enable(admin, sender)
    settings.SKIP_ENV_VAR = False
    monkeypatch.setenv("EMAIL_HOST", "smtp.example.org")
    assert is_email_configured()
    smtp = {
        "EMAIL_HOST": "smtp2.example.org",
        "EMAIL_PORT": "587",
        "EMAIL_FROM": "mail@example.org",
        "ENABLE_SMTP": "1",
    }
    assert admin.patch(CONFIG, smtp, format="json").status_code == 400
    assert admin.delete(CONFIG + "disable-email-feature/").status_code == 400
    assert microsoft365.load_config()["fingerprint"] == sender["fingerprint"]


def test_admin_disable_blocks_environment_host_fallback_when_setting_is_missing(admin, monkeypatch):
    InstanceConfiguration.objects.filter(key="EMAIL_HOST").delete()
    monkeypatch.setenv("EMAIL_HOST", "smtp.example.org")
    assert is_email_configured()
    assert admin.delete(CONFIG + "disable-email-feature/").status_code == 200
    assert not is_email_configured()
    with pytest.raises(microsoft365.MailError, match="disabled"):
        email_connection()


@pytest.mark.parametrize("cached_origin", [b"https://plane.example.org", None])
def test_workspace_invitation_and_issue_update_send_through_graph(
    admin, sender, provider, create_user, roster, workspace, settings, cached_origin
):
    enable(admin, sender)
    user, member, _ = roster
    user.set_password("now-set")
    user.save()
    invite = WorkspaceMemberInvite.objects.create(email="new@example.org", token="invite-token", workspace=workspace)
    workspace_invitation(invite.email, workspace.id, invite.token, settings.APP_BASE_URL, create_user.email)
    assert len(provider[1]) == 1
    assert "invite-token" in provider[1][0].get_body(("html",)).get_content()
    issue = Issue.objects.create(project=member.project, workspace=workspace, name="Test mail")
    log = EmailNotificationLog.objects.create(
        receiver=user, triggered_by=create_user, entity_identifier=issue.id, entity_name="issue", data={}
    )
    data = {
        str(create_user.pk): [
            {
                "issue_activity": {
                    "activity_time": timezone.now().isoformat(),
                    "field": "priority",
                    "old_value": "low",
                    "new_value": "high",
                }
            }
        ]
    }
    with (
        patch("plane.bgtasks.email_notification_task.redis_instance") as redis,
        patch("plane.bgtasks.email_notification_task.acquire_lock", return_value=True),
    ):
        redis.return_value.get.return_value = cached_origin
        send_email_notification(issue.id, data, user.pk, [log.pk])
        # A redelivery after the first worker released its lock must not send a second digest.
        send_email_notification(issue.id, data, user.pk, [log.pk])
    log.refresh_from_db()
    assert log.sent_at and len(provider[1]) == 2
    assert provider[1][1]["To"] == user.email and "Test mail" in provider[1][1]["Subject"]
    assert f"{settings.APP_BASE_URL}/{workspace.slug}/projects/" in provider[1][1].get_body(("html",)).get_content()


@pytest.mark.parametrize("removed", ["project", "workspace", "user", "pending_activation"])
def test_queued_digest_rechecks_access_before_sending(admin, sender, provider, create_user, roster, settings, removed):
    enable(admin, sender)
    user, member, _ = roster
    if removed != "pending_activation":
        user.set_password("now-set")
        user.save()
    issue = Issue.objects.create(project=member.project, name="No longer shared")
    log = EmailNotificationLog.objects.create(
        receiver=user, triggered_by=create_user, entity_identifier=issue.id, entity_name="issue", data={}
    )
    if removed == "project":
        ProjectMember.objects.filter(pk=member.pk).delete()
    elif removed == "workspace":
        WorkspaceMember.objects.filter(member=user).update(is_active=False)
    elif removed == "user":
        User.objects.filter(pk=user.pk).update(is_active=False)
    with patch("plane.bgtasks.email_notification_task.redis_instance") as redis:
        redis.return_value.get.return_value = settings.APP_BASE_URL.encode()
        send_email_notification(issue.id, {}, user.pk, [log.pk])
    log.refresh_from_db()
    assert log.sent_at is None and not provider[1]


@pytest.mark.parametrize("delay", [0, 17])
def test_throttled_digest_retries_after_graph_delay_without_duplicate_mail(
    admin, sender, provider, create_user, roster, delay
):
    enable(admin, sender)
    user, member, _ = roster
    user.set_password("now-set")
    user.save()
    issue = Issue.objects.create(project=member.project, name="Delayed mail")
    log = EmailNotificationLog.objects.create(
        receiver=user,
        triggered_by=create_user,
        entity_identifier=issue.id,
        entity_name="issue",
        data={},
        processed_at=timezone.now(),
    )
    args = (issue.id, {}, user.pk, [log.pk])
    with patch("plane.bgtasks.email_notification_task.redis_instance") as redis:
        redis.return_value.get.return_value = None

        def requeue(*, exc, countdown):
            # Another worker can consume the retry as soon as it is published.
            redis.return_value.delete.assert_called_once_with(redis.return_value.set.call_args.args[0])
            assert countdown == delay
            raise Retry(exc=exc)

        with (
            patch.object(httpx, "post", return_value=httpx.Response(429, headers={"Retry-After": str(delay)})),
            patch.object(send_email_notification, "retry", side_effect=requeue),
            pytest.raises(Retry),
        ):
            send_email_notification(*args)
        log.refresh_from_db()
        assert log.sent_at is None
        send_email_notification(*args)
        send_email_notification(*args)
    log.refresh_from_db()
    assert log.sent_at and len(provider[1]) == 1


def test_environment_smtp_and_graph_login_share_delivery_check(admin, sender, provider, monkeypatch, settings):
    InstanceConfiguration.objects.filter(key="EMAIL_HOST").delete()
    monkeypatch.setenv("EMAIL_HOST", "smtp.example.org")
    assert is_email_configured()
    monkeypatch.delenv("EMAIL_HOST")
    assert not is_email_configured()
    enable(admin, sender)
    address = "login@example.org"
    with patch("plane.bgtasks.magic_link_code_task.magic_link.delay") as enqueue:
        result = APIClient().post(reverse("magic-generate"), {"email": address}, format="json")
        assert result.status_code == 200, result.content
        assert enqueue.call_args.args[0] == address
    settings.SKIP_ENV_VAR = False
    assert not is_email_configured()
    assert admin.post(GRAPH, {**sender, "action": "check"}, format="json").status_code == 400
    assert not provider[1]


def test_setup_code_only_confirms_the_graph_sender_that_delivered_it(admin, sender, provider):
    enable(admin, sender)
    for key, value in (("ENABLE_EMAIL_PASSWORD", "1"), ("ENABLE_MAGIC_LINK_LOGIN", "0")):
        InstanceConfiguration.objects.update_or_create(key=key, defaults={"category": "AUTHENTICATION", "value": value})
    policy_url = BASE + "email-verification/"
    assert admin.post(policy_url, {"action": "send"}, format="json").status_code == 200
    (message,) = provider[1]
    code = re.search(r"\b\d{6}\b", message.get_body().get_content()).group()
    enable(admin, {**sender, "sender": "replacement@example.org"})
    stale = admin.post(policy_url, {"action": "enable", "code": code}, format="json")
    assert stale.status_code == 400
    assert "Email settings changed" in stale.json()["error"]
    assert not InstanceConfiguration.objects.filter(key="REQUIRE_EMAIL_CODE", value="1").exists()


def test_two_step_sign_in_sends_the_code_through_graph(admin, sender, provider, client, create_user, user_data):
    enable(admin, sender)
    for key, value in (("ENABLE_EMAIL_PASSWORD", "1"), ("ENABLE_MAGIC_LINK_LOGIN", "0"), ("REQUIRE_EMAIL_CODE", "1")):
        InstanceConfiguration.objects.update_or_create(key=key, defaults={"category": "AUTHENTICATION", "value": value})
    response = client.post(
        "/auth/sign-in/", {"email": create_user.email, "password": user_data["password"], "next_path": "/team/"}
    )
    assert response.url == "/auth/email-verification/" and SESSION_KEY not in client.session
    (message,) = provider[1]
    assert message["To"] == create_user.email
    assert message["From"].addresses[0].addr_spec == sender["sender"]
    code = re.search(r"\b\d{6}\b", message.get_body().get_content()).group()
    assert code not in message["Subject"]
    form_id = client.get(response.url).context["form_id"]
    assert client.post(response.url, {"code": code, "form_id": form_id}).status_code == 302
    assert client.session[SESSION_KEY] == str(create_user.pk)


def test_first_enable_skips_disabled_history_but_provider_switch_preserves_pending_mail(
    admin, sender, provider, create_user
):
    def queue():
        return EmailNotificationLog.objects.create(
            receiver=create_user, triggered_by=create_user, entity_identifier=uuid4(), entity_name="issue", data={}
        )

    old = queue()
    enable(admin, sender)
    old.refresh_from_db()
    assert old.processed_at and old.sent_at is None
    queued = queue()
    config = {
        "EMAIL_HOST": "smtp.example.org",
        "EMAIL_PORT": "587",
        "ENABLE_SMTP": "1",
        "EMAIL_FROM": "smtp@example.org",
    }
    assert admin.patch(CONFIG, config, format="json").status_code == 200
    queued.refresh_from_db()
    assert queued.processed_at is None
    response = admin.post(
        GRAPH,
        {"action": "generate", "expires_on": (timezone.now().date() + timedelta(days=1)).isoformat()},
        format="json",
    )
    enable(admin, {**sender, "fingerprint": response.json()["pending"]["fingerprint"]})
    queued.refresh_from_db()
    assert queued.processed_at is None and not provider[1]
