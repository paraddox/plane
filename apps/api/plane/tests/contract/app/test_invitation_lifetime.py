# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from datetime import timedelta
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from plane.db.models import Project, ProjectMemberInvite, User, WorkspaceMember, WorkspaceMemberInvite

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("project_invite", [False, True])
def test_link_expires_two_weeks_after_creation_not_last_edit(workspace, project_invite):
    base = f"/api/workspaces/{workspace.slug}"
    details = dict(workspace=workspace, email="guest@example.org", token="example")
    if project_invite:
        project = Project.objects.create(workspace=workspace, name="Test", identifier="TST")
        invite = ProjectMemberInvite.objects.create(project=project, **details)
        path = f"{base}/projects/{project.pk}/join/{invite.pk}/"
    else:
        invite = WorkspaceMemberInvite.objects.create(**details)
        path = f"{base}/invitations/{invite.pk}/join/"
    client = APIClient()
    deadline = invite.created_at + timedelta(weeks=2)
    with patch("django.utils.timezone.now", return_value=deadline):
        invite.message = "Edited message"
        invite.save()
        assert client.get(path).status_code == 200
    with patch("django.utils.timezone.now", return_value=deadline + timedelta(seconds=1)):
        assert client.get(path).status_code == 404
        response = client.post(path, {"accepted": True, "token": invite.token, "email": invite.email}, format="json")
        assert response.status_code == 404
        invite.refresh_from_db()
        assert not invite.accepted and not invite.responded_at


def test_expired_invitation_cannot_be_claimed_from_inbox(workspace):
    user = User.objects.create(username="guest", email="guest@example.org")
    invite = WorkspaceMemberInvite.objects.create(workspace=workspace, email=user.email, token="example")
    client = APIClient()
    client.force_authenticate(user=user)
    path = "/api/users/me/workspaces/invitations/"
    with patch("django.utils.timezone.now", return_value=invite.created_at + timedelta(days=15)):
        assert client.get(path).json() == []
        response = client.post(path, {"invitations": [str(invite.pk)]}, format="json")
        assert response.status_code == 204
        assert not WorkspaceMember.objects.filter(workspace=workspace, member=user).exists()


@pytest.mark.parametrize("public_api", [False, True])
def test_new_invite_replaces_only_the_expired_record(workspace, session_client, api_key_client, public_api):
    old = WorkspaceMemberInvite.objects.create(workspace=workspace, email="guest@example.org", token="old")
    data = {"email": old.email, "role": 15}
    path = f"workspaces/{workspace.slug}/invitations/"
    with patch("django.utils.timezone.now", return_value=old.created_at + timedelta(days=15)):
        current = WorkspaceMemberInvite.objects.create(workspace=workspace, email="other@example.org", token="other")
        if public_api:
            response = api_key_client.post(f"/api/v1/{path}", data, format="json")
            assert response.status_code == 201
        else:
            with patch("plane.app.views.workspace.invite.workspace_invitation.delay") as send, patch(
                "plane.app.views.workspace.invite.track_event.delay"
            ):
                response = session_client.post(f"/api/{path}", {"emails": [data]}, format="json")
            assert response.status_code == 200
        fresh = WorkspaceMemberInvite.objects.get(workspace=workspace, email=old.email)
        assert fresh.pk != old.pk and fresh.token != old.token
        assert WorkspaceMemberInvite.objects.filter(pk=current.pk).exists()
        assert not WorkspaceMemberInvite.objects.filter(pk=old.pk).exists()
        if not public_api:
            assert send.call_args.args[2] == fresh.token
    with patch("django.utils.timezone.now", return_value=fresh.created_at + timedelta(days=14)):
        response = APIClient().post(
            f"/api/{path}{fresh.pk}/join/", {"accepted": True, "token": fresh.token}, format="json"
        )
        assert response.status_code == 200
