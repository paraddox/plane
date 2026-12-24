# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Shared checks for issuing first-password links from a signed provisioning receipt."""

import os
from collections import defaultdict
from urllib.parse import urlsplit

from django.core import signing

from plane.authentication.utils.host import base_host
from plane.db.models import Project, ProjectMember, User, WorkspaceMember
from plane.db.models.project import ROLE
from plane.license.models import Instance
from plane.license.utils.instance_value import get_configuration_value


class ActivationError(ValueError):
    pass


def _check(condition, message):
    if not condition:
        raise ActivationError(message)


def site():
    _check(Instance.objects.filter(is_setup_done=True).exists(), "Set up the Plane instance first")
    # Plane otherwise generates a process-local signing key at startup.
    _check(os.getenv("SECRET_KEY"), "Use the same configured SECRET_KEY as the running Plane API")
    (enabled,) = get_configuration_value(
        [{"key": "ENABLE_EMAIL_PASSWORD", "default": os.environ.get("ENABLE_EMAIL_PASSWORD")}]
    )
    _check(enabled != "0", "Enable email and password sign-in before activation")
    origin = (base_host(request=None, is_app=True) or "").rstrip("/")
    url = urlsplit(origin)
    _check(
        url.hostname
        and not (url.username or url.password or url.path or url.query or url.fragment)
        and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))),
        "Check Plane's app URL: use an HTTPS origin or a loopback test server",
    )
    return origin


def pending(workspace_id, expected, projects, *, converting=False, lock=False):
    users = User.objects.filter(
        pk__in=expected,
        is_active=True,
        is_bot=False,
        is_staff=False,
        is_superuser=False,
        is_managed=False,
        is_email_verified=False,
        is_password_autoset=False,
        masked_at__isnull=True,
        profile__isnull=False,
        instance_owner__isnull=True,
        owner_workspace__isnull=True,
        accounts__isnull=True,
    ).order_by("pk")
    if lock:
        users = users.select_for_update(of=("self",))
    # Conversion must cover the entire reviewed batch. Refresh only covers still-eligible recipients.
    members = [u for u in users if u.email == expected[str(u.pk)]]
    _check(not converting or len(members) == len(expected), "Missing or ineligible placeholder account")
    members = [u for u in members if not (u.has_usable_password() or u.last_login or u.last_login_time)]
    _check(not converting or len(members) == len(expected), "A placeholder already has sign-in history or a password")
    for model, field in ((WorkspaceMember, "workspace_id"), (ProjectMember, "project_id")):
        memberships = model.objects.filter(member__in=members, is_active=True)
        if lock:
            memberships = memberships.select_for_update()
        actual = defaultdict(set)
        for member_id, target_id, role in memberships.values_list("member_id", field, "role"):
            actual[member_id].add((str(target_id), role))
        eligible = []
        for user in members:
            scope = [str(workspace_id)] if model == WorkspaceMember else projects[str(user.pk)]
            roles = scope if isinstance(scope, dict) else dict.fromkeys(scope, ROLE.MEMBER.value)
            if roles and actual[user.pk] == set(roles.items()):
                eligible.append(user)
        members = eligible
        _check(not converting or len(members) == len(expected), "Unexpected membership or role")
    return members


def receipt_members(signed_receipt, *, lock=False, user_id=None):
    """Recheck the signed scope before renewing or expanding it in a reviewed batch."""
    try:
        receipt = signing.Signer(salt="monday-import.accounts").unsign_object(signed_receipt)
    except signing.BadSignature:
        raise ActivationError("Invalid activation receipt for this instance") from None
    active = Project.objects.filter(archived_at=None, workspace__deleted_at=None)
    if "project" in receipt:
        # The original pilot issued a signed receipt for a single project.
        project = active.filter(pk=receipt["project"]).first()
        _check(project, "Activation project is missing or archived")
        workspace_id = project.workspace_id
        projects = {key: {str(project.pk): ROLE.MEMBER.value} for key in receipt["users"]}
    else:
        workspace_id = receipt["workspace"]
        projects = {
            key: scope if isinstance(scope, dict) else dict.fromkeys(scope, ROLE.MEMBER.value)
            for key, scope in receipt["projects"].items()
        }
    active_ids = {str(pk) for pk in active.filter(workspace_id=workspace_id).values_list("pk", flat=True)}
    expected = receipt["users"]
    if user_id is not None:
        _check(user_id in expected, "The selected account is not part of this receipt")
        expected = {user_id: expected[user_id]}
    members = pending(workspace_id, expected, projects, lock=lock)
    members = [u for u in members if set(projects[str(u.pk)]) <= active_ids]
    return workspace_id, projects, members, len(expected) - len(members)
