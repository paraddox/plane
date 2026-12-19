"""Manual activation for imported members. Never call the invitation or email endpoints."""

import json
import os
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from access import email_domains
from destination import fingerprint
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from plane.authentication.utils.host import base_host
from plane.authentication.views.app.password_management import generate_password_token
from plane.db.models import Profile, Project, ProjectMember, User, WorkspaceMember
from plane.db.models.project import ROLE
from plane.db.models.user import get_default_onboarding
from plane.license.models import Instance
from plane.license.utils.instance_value import get_configuration_value
from source import ImportProblem, read, require


def site():
    require(Instance.objects.filter(is_setup_done=True).exists(), "Set up the Plane instance first")
    # Plane otherwise generates a process-local signing key at startup.
    require(os.getenv("SECRET_KEY"), "Use the same configured SECRET_KEY as the running Plane API")
    (enabled,) = get_configuration_value(
        [{"key": "ENABLE_EMAIL_PASSWORD", "default": os.environ.get("ENABLE_EMAIL_PASSWORD")}]
    )
    require(enabled != "0", "Enable email and password sign-in before activation")
    origin = (base_host(request=None, is_app=True) or "").rstrip("/")
    url = urlsplit(origin)
    require(
        url.hostname
        and not (url.username or url.password or url.path or url.query or url.fragment)
        and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))),
        "Check Plane's app URL: use an HTTPS origin or a loopback test server",
    )
    return origin


def monday_email(person, domains):
    email = (person.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ImportProblem(f"Invalid or missing Monday email for {person['id']}") from None
    require(email.rsplit("@", 1)[1] in domains, "Unexpected Monday email domain")
    return email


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
    require(not converting or len(members) == len(expected), "Missing or ineligible placeholder account")
    members = [u for u in members if not (u.has_usable_password() or u.last_login or u.last_login_time)]
    require(not converting or len(members) == len(expected), "A placeholder already has sign-in history or a password")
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
        require(not converting or len(members) == len(expected), "Unexpected membership or role")
    return members


def save_links(output, origin, workspace_id, members, projects):
    expires = timezone.now().replace(microsecond=0) + timedelta(seconds=settings.PASSWORD_RESET_TIMEOUT)
    links = []
    for user in sorted(members, key=lambda u: u.email):
        uid, token = generate_password_token(user)
        query = urlencode({"uidb64": uid, "token": token, "email": user.email})
        links.append(
            {
                "name": user.display_name,
                "email": user.email,
                "activation_url": f"{origin}/accounts/reset-password/?{query}",
            }
        )
    # Bind refreshes to the exact accounts converted on this instance, not editable email strings.
    receipt = signing.Signer(salt="monday-import.accounts").sign_object(
        {
            "workspace": str(workspace_id),
            "projects": {str(u.pk): projects[str(u.pk)] for u in members},
            "users": {str(u.pk): u.email for u in members},
        }
    )
    result = {"links": len(links), "expires_at": expires.isoformat(), "site": origin, "output": str(output)}
    data = {"expires_at": result["expires_at"], "accounts": links, "receipt": receipt}
    try:
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise ImportProblem(f"Cannot create private activation file: {exc}") from None
    return result


def convert(args, target):
    writing = args.command == "activate-accounts"
    origin = site()
    accounts = target.plan["accounts"]
    expected = {str(target.user(address).pk): address for address in accounts}
    projects = {key: [str(target.project.pk)] for key in expected}
    members = pending(target.project.workspace_id, expected, projects, converting=True, lock=writing)
    domains = email_domains(args.email_domain)
    destinations = {}
    for user in members:
        person = accounts[user.email]
        email = monday_email(person, domains)
        require(user.display_name == person["name"], f"Placeholder name differs from Monday user {person['id']}")
        destinations[user.pk] = email
    emails = set(destinations.values())
    require(len(emails) == len(accounts), "Duplicate Monday email")
    require(
        not User.objects.annotate(address=Lower("email")).filter(address__in=emails).exists(), "Email already in Plane"
    )
    digest = fingerprint([target.digest, origin, domains, settings.PASSWORD_RESET_TIMEOUT])
    result = {"target": target.identity, "accounts": len(members), "email_domains": domains, "site": origin}
    if not writing:
        return dict(result, status="ready", confirm=digest, lifetime_seconds=settings.PASSWORD_RESET_TIMEOUT)
    require(args.confirm == digest, "Accounts or target changed. Run check-accounts again")
    for user in members:
        user.email = destinations[user.pk]
        user.save(update_fields=["email", "updated_at"])
    Profile.objects.filter(user_id__in=destinations.keys()).update(
        last_workspace_id=target.project.workspace_id,
        is_onboarded=True,
        onboarding_step=dict.fromkeys(get_default_onboarding(), True),
    )
    return dict(
        result, status="converted", **save_links(args.output, origin, target.project.workspace_id, members, projects)
    )


def receipt_members(previous, *, lock=False):
    """Recheck the signed scope before renewing or expanding it in a reviewed batch."""
    try:
        receipt = signing.Signer(salt="monday-import.accounts").unsign_object(read(previous)["receipt"])
    except signing.BadSignature:
        raise ImportProblem("Invalid activation receipt for this instance") from None
    active = Project.objects.filter(archived_at=None, workspace__deleted_at=None)
    if "project" in receipt:
        # The original pilot issued a signed receipt for a single project.
        project = active.filter(pk=receipt["project"]).first()
        require(project, "Activation project is missing or archived")
        workspace_id = project.workspace_id
        projects = {key: {str(project.pk): ROLE.MEMBER.value} for key in receipt["users"]}
    else:
        workspace_id = receipt["workspace"]
        projects = {
            key: scope if isinstance(scope, dict) else dict.fromkeys(scope, ROLE.MEMBER.value)
            for key, scope in receipt["projects"].items()
        }
    active_ids = {str(pk) for pk in active.filter(workspace_id=workspace_id).values_list("pk", flat=True)}
    members = pending(workspace_id, receipt["users"], projects, lock=lock)
    members = [u for u in members if set(projects[str(u.pk)]) <= active_ids]
    return workspace_id, projects, members, len(receipt["users"]) - len(members)


def refresh(previous, output):
    require(not settings.DATABASE_ROUTERS, "Disable read replicas for the one-shot process (ENABLE_READ_REPLICA=0)")
    with transaction.atomic(durable=True):
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        workspace_id, projects, members, skipped = receipt_members(previous)
        if not members:
            return {"status": "no eligible accounts", "links": 0, "skipped": skipped}
        return {
            "status": "refreshed",
            "skipped": skipped,
            **save_links(output, site(), workspace_id, members, projects),
        }
