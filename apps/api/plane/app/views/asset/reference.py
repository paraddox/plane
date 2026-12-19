# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response

from plane.app.permissions import ROLE, allow_permission
from plane.app.views.base import BaseAPIView
from plane.db.models import AttachmentReference, ProjectAccessRequest, ProjectMember, WorkspaceMember
from plane.settings.storage import S3Storage


def workspace_member(slug, user):
    return get_object_or_404(
        WorkspaceMember,
        member=user,
        member__is_active=True,
        workspace__slug=slug,
        workspace__deleted_at__isnull=True,
        is_active=True,
    )


def can_read_attachment(member, asset):
    role = (
        ProjectMember.objects.filter(
            workspace_id=member.workspace_id, project_id=asset.project_id, member_id=member.member_id, is_active=True
        )
        .values_list("role", flat=True)
        .first()
    )
    if role == ROLE.GUEST.value:
        return asset.project.guest_view_all_features or asset.issue.created_by_id == member.member_id
    return role in (ROLE.MEMBER.value, ROLE.ADMIN.value)


class CreateAttachmentReferenceEndpoint(BaseAPIView):
    def post(self, request, slug, project_id, issue_id, asset_id):
        member = workspace_member(slug, request.user)
        asset = get_object_or_404(
            AttachmentReference.eligible_assets(member.workspace_id),
            project_id=project_id,
            issue_id=issue_id,
            pk=asset_id,
        )
        if not can_read_attachment(member, asset):
            raise NotFound()
        reference, _ = AttachmentReference.objects.get_or_create(asset=asset)
        return Response({"path": reference.path(slug)})


@method_decorator(never_cache, name="dispatch")
class AttachmentReferenceEndpoint(BaseAPIView):
    def resolve(self, request, slug, reference_id):
        member = workspace_member(slug, request.user)
        asset = get_object_or_404(
            AttachmentReference.eligible_assets(member.workspace_id),
            attachment_reference__id=reference_id,
            attachment_reference__deleted_at__isnull=True,
        )
        return member, asset

    def get(self, request, slug, reference_id):
        member, asset = self.resolve(request, slug, reference_id)
        if not can_read_attachment(member, asset):
            if "download" in request.query_params:
                raise PermissionDenied()
            requested = ProjectAccessRequest.objects.filter(project=asset.project, requester=member).exists()
            return Response({"restricted": True, "requested": requested})
        if "download" in request.query_params:
            url = S3Storage(request=request).generate_presigned_url(
                object_name=asset.asset.name, disposition="attachment", filename=asset.attributes["name"]
            )
            if not url:
                return Response({"error": "Download unavailable."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            return HttpResponseRedirect(url)
        return Response(
            {
                "restricted": False,
                "name": asset.attributes["name"],
                "image": asset.attributes.get("type") in {"image/png", "image/jpeg", "image/webp", "image/gif"},
                "project": asset.project.name,
                "work_item": f"{asset.project.identifier}-{asset.issue.sequence_id}",
            }
        )

    def post(self, request, slug, reference_id):
        member, asset = self.resolve(request, slug, reference_id)
        if can_read_attachment(member, asset):
            return Response({"error": "You already have access."}, status=status.HTTP_409_CONFLICT)
        ProjectAccessRequest.objects.get_or_create(project=asset.project, requester=member)
        return Response({"restricted": True, "requested": True})


class ProjectAccessRequestEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN])
    def get(self, request, slug, project_id):
        member = workspace_member(slug, request.user)
        pending = (
            ProjectAccessRequest.objects.filter(
                workspace_id=member.workspace_id,
                project_id=project_id,
                project__archived_at__isnull=True,
                project__deleted_at__isnull=True,
                requester__workspace_id=member.workspace_id,
                requester__is_active=True,
                requester__deleted_at__isnull=True,
                requester__member__is_active=True,
            )
            .select_related("requester__member")
            .order_by("created_at")
        )
        return Response(
            [
                {"id": row.id, "member_id": row.requester.member_id, "display_name": row.requester.member.display_name}
                for row in pending
            ]
        )


class DismissProjectAccessRequestEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN])
    def delete(self, request, slug, project_id, pk):
        member = workspace_member(slug, request.user)
        ProjectAccessRequest.objects.filter(pk=pk, workspace_id=member.workspace_id, project_id=project_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
