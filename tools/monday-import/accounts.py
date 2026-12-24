"""Manual activation for imported members. Never call the invitation or email endpoints."""

import json
import os
from datetime import timedelta
from urllib.parse import urlencode

from access import email_domains
from destination import fingerprint
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from plane.authentication import activation
from plane.authentication.views.app.password_management import generate_password_token
from plane.db.models import Profile, User
from plane.db.models.user import get_default_onboarding
from source import ImportProblem, read, require


def checked(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except activation.ActivationError as exc:
        raise ImportProblem(str(exc)) from None


def site():
    return checked(activation.site)


def monday_email(person, domains):
    email = (person.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ImportProblem(f"Invalid or missing Monday email for {person['id']}") from None
    require(email.rsplit("@", 1)[1] in domains, "Unexpected Monday email domain")
    return email


def pending(workspace_id, expected, projects, *, converting=False, lock=False):
    return checked(activation.pending, workspace_id, expected, projects, converting=converting, lock=lock)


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
    return checked(activation.receipt_members, read(previous)["receipt"], lock=lock)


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
