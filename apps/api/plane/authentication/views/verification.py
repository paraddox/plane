# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from urllib.parse import urljoin
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST
from redis.exceptions import RedisError

from plane.authentication.adapter.error import AuthenticationException
from plane.authentication.email_verification import (
    CODE_LIFETIME,
    VerificationError,
    account_proof,
    forget_browsers,
    issue_code,
    policy_version,
    read_challenge,
    trust_browser,
    trusted_generation,
    verify_code,
)
from plane.authentication.provider.credentials.email import EmailProvider
from plane.authentication.rate_limit import is_authentication_rate_limited
from plane.authentication.utils.host import base_host
from plane.authentication.utils.login import user_login
from plane.authentication.utils.redirection_path import get_redirection_path
from plane.authentication.utils.user_auth_workflow import post_user_auth_workflow
from plane.db.models import Profile, User
from plane.license.models import Instance, InstanceAdmin
from plane.utils.ip_address import get_client_ip
from plane.utils.path_validator import get_allowed_hosts, get_safe_redirect_url, validate_next_path

ROUTES = {"app": "email-verification", "space": "space-email-verification", "admin": "admin-email-verification"}
CHALLENGE_COOKIE = "plane_email_challenge"
EXPIRED = "This verification has expired. Sign in again to get a new code."
UNAVAILABLE = "Verification is temporarily unavailable. Try again or contact your administrator."


def _page(request, scope, *, data=None, error=None, resent=False, status=200):
    response = render(
        request,
        "email_verification.html",
        {
            "email": data["email"] if data else None,
            "form_id": data["form_id"] if data else None,
            "action": reverse(ROUTES[scope]),
            "start_url": base_host(
                request, is_app=scope == "app", is_space=scope == "space", is_admin=scope == "admin"
            ),
            "error": error,
            "resent": resent,
            "trust": request.POST.get("trust_browser") == "1",
        },
        status=status,
    )
    add_never_cache_headers(response)
    response["Referrer-Policy"] = "same-origin"
    return response


def _begin(request, scope, version, email, next_path, **identity):
    data = {
        "email": email,
        "scope": scope,
        "version": version,
        "next_path": validate_next_path(next_path),
        "form_id": uuid4().hex,
        **identity,
    }
    try:
        handle = issue_code(data)
    except VerificationError as exc:
        return _page(request, scope, error=str(exc), status=exc.status)
    except RedisError:
        return _page(request, scope, error=UNAVAILABLE, status=503)
    path = reverse(ROUTES[scope])
    response = HttpResponseRedirect(path)
    response.set_cookie(
        CHALLENGE_COOKIE,
        handle,
        path=path,
        max_age=CODE_LIFETIME,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
    )
    add_never_cache_headers(response)
    return response


def _login(request, user, scope, next_path):
    if scope == "admin":
        user.last_active = timezone.now()
        user.last_login_time = timezone.now()
        user.last_login_ip = get_client_ip(request=request)
        user.last_login_uagent = request.META.get("HTTP_USER_AGENT", "")
        user.token_updated_at = timezone.now()
        user.save()
        user_login(request=request, user=user, is_admin=True)
        return HttpResponseRedirect(urljoin(base_host(request, is_admin=True), "general/"))
    if scope == "space":
        user_login(request=request, user=user, is_space=True)
        base = base_host(request, is_space=True)
        url = f"{base.rstrip('/')}{validate_next_path(next_path)}"
        return HttpResponseRedirect(
            url if url_has_allowed_host_and_scheme(url, allowed_hosts=get_allowed_hosts()) else base
        )
    user_login(request=request, user=user, is_app=True)
    return HttpResponseRedirect(
        get_safe_redirect_url(
            base_url=base_host(request, is_app=True), next_path=next_path or get_redirection_path(user)
        )
    )


def password_login(request, scope, next_path=None, *, provider=None, admin=None):
    """Called after the admin password check, or instead of immediate app/space authentication."""
    version = policy_version()
    if not version:
        user = admin if scope == "admin" else provider.authenticate()
        return _login(request, user, scope, next_path)

    if scope == "admin":
        user = admin
    else:
        user = provider.set_user_data()
        if provider.is_signup:
            provider.check_signup(provider.key)
            provider.validate_password(provider.key)
            return _begin(request, scope, version, provider.key, next_path, password_hash=make_password(provider.code))
    if not user.is_active:
        return _page(request, scope, error="This account is inactive. Contact your administrator.", status=403)
    identity = {"user_id": str(user.pk), "proof": account_proof(user)}
    generation = trusted_generation(request, user, scope, version)
    if not generation:
        return _begin(request, scope, version, user.email, next_path, **identity)
    data = {"email": user.email, "scope": scope, "version": version, "next_path": next_path, **identity}
    try:
        return _complete(request, data, generation=generation)
    except VerificationError as exc:
        return _page(request, scope, error=str(exc), status=exc.status)


def _valid_user(data, *, lock=False):
    users = User.objects.using("default")
    if lock:
        users = users.select_for_update()
    user = users.filter(pk=data["user_id"], email=data["email"], is_active=True).first()
    if not user or account_proof(user) != data["proof"]:
        raise VerificationError(EXPIRED)
    if data["scope"] == "admin" and not InstanceAdmin.objects.filter(user=user, instance__is_setup_done=True).exists():
        raise VerificationError(EXPIRED)
    return user


@transaction.atomic
def _complete(request, data, *, generation=None):
    scope = data["scope"]
    if data["version"] != policy_version() or not Instance.objects.filter(is_setup_done=True).exists():
        raise VerificationError(EXPIRED)
    if scope == "admin":
        user = _valid_user(data, lock=True)
    else:
        provider = EmailProvider(request, key=data["email"])
        if "password_hash" in data:
            provider.check_signup(data["email"])
            try:
                user = User.objects.create(
                    email=data["email"], username=uuid4().hex, password=data["password_hash"], is_email_verified=True
                )
            except IntegrityError:
                # The address may have been registered in another browser.
                raise VerificationError(EXPIRED) from None
            Profile.objects.create(user=user)
        else:
            user = _valid_user(data, lock=True)
            user.is_email_verified = True
        provider.save_user_data(user)
        if scope == "app":
            post_user_auth_workflow(user, "password_hash" not in data, request)

    response = _login(request, user, scope, data["next_path"])
    if generation is not None or request.POST.get("trust_browser") == "1":
        trust_browser(response, user, scope, data["version"], generation=generation)
    response.delete_cookie(CHALLENGE_COOKIE, path=reverse(ROUTES[scope]), samesite="Lax")
    return response


@method_decorator(sensitive_post_parameters("code"), name="dispatch")
class EmailVerificationView(View):
    scope = "app"

    def get(self, request):
        try:
            data = read_challenge(request.COOKIES.get(CHALLENGE_COOKIE), self.scope)
        except RedisError:
            return _page(request, self.scope, error=UNAVAILABLE, status=503)
        if not data or not data.get("form_id") or data["version"] != policy_version():
            return _page(request, self.scope, error=EXPIRED, status=400)
        return _page(request, self.scope, data=data)

    def post(self, request):
        scope = self.scope
        handle = request.COOKIES.get(CHALLENGE_COOKIE)
        try:
            data = read_challenge(handle, scope)
            # Tabs share the cookie. A form from an earlier sign-in must not act on a newer one.
            if not data or not data.get("form_id") or data["form_id"] != request.POST.get("form_id"):
                raise VerificationError(EXPIRED)
            if data["version"] != policy_version():
                raise VerificationError(EXPIRED)
            if is_authentication_rate_limited(request, scope="email_verification", identifier=data["email"]):
                return _page(request, scope, error="Too many attempts. Try again later.", status=429)
            if request.POST.get("action") == "resend":
                if "user_id" in data:
                    _valid_user(data)
                try:
                    issue_code(data, handle)
                except VerificationError as exc:
                    # A blocked resend does not invalidate the code already in the user's inbox.
                    return _page(request, scope, data=read_challenge(handle, scope), error=str(exc), status=exc.status)
                return _page(request, scope, data=data, resent=True)
            result = verify_code(handle, data, request.POST.get("code", ""))
            if result == "invalid":
                return _page(request, scope, data=data, error="That code is incorrect. Try again.", status=400)
            if result == "limited":
                return _page(request, scope, error="Too many attempts. Try again later.", status=429)
            if result != "valid":
                raise VerificationError(EXPIRED)
            return _complete(request, data)
        except AuthenticationException:
            return _page(request, scope, error="This sign-in method is no longer available.", status=403)
        except VerificationError as exc:
            return _page(request, scope, error=str(exc), status=exc.status)
        except RedisError:
            return _page(request, scope, error=UNAVAILABLE, status=503)


@require_POST
def forget_trusted_browsers(request):
    if not request.user.is_authenticated:
        return HttpResponse(status=403)
    forget_browsers(request.user)
    response = HttpResponse(status=204)
    response.delete_cookie("plane_trusted_browser", path="/auth/", samesite="Lax")
    response.delete_cookie("plane_trusted_admin_browser", path="/api/instances/admins/", samesite="Lax")
    return response
