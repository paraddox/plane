# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Python imports
from uuid import uuid4

# Django import
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Cast, Concat

# Module import
from plane.utils.path_validator import sanitize_filename

from .base import BaseModel


def static_asset_url(asset_field: str) -> Concat:
    # PostgreSQL needs a text expression when concatenating a UUID with a path.
    return Concat(models.Value("/api/assets/v2/static/"), Cast(asset_field, models.CharField()), models.Value("/"))


def get_upload_path(instance, filename):
    filename = sanitize_filename(filename) or uuid4().hex
    if instance.workspace_id is not None:
        return f"{instance.workspace.id}/{uuid4().hex}-{filename}"
    return f"user-{uuid4().hex}-{filename}"


def file_size(value):
    if value.size > settings.FILE_SIZE_LIMIT:
        raise ValidationError("File too large. Size should not exceed 5 MB.")


class FileAsset(BaseModel):
    """
    A file asset.
    """

    class EntityTypeContext(models.TextChoices):
        ISSUE_ATTACHMENT = "ISSUE_ATTACHMENT"
        ISSUE_DESCRIPTION = "ISSUE_DESCRIPTION"
        COMMENT_DESCRIPTION = "COMMENT_DESCRIPTION"
        PAGE_DESCRIPTION = "PAGE_DESCRIPTION"
        USER_COVER = "USER_COVER"
        USER_AVATAR = "USER_AVATAR"
        WORKSPACE_LOGO = "WORKSPACE_LOGO"
        PROJECT_COVER = "PROJECT_COVER"
        DRAFT_ISSUE_ATTACHMENT = "DRAFT_ISSUE_ATTACHMENT"
        DRAFT_ISSUE_DESCRIPTION = "DRAFT_ISSUE_DESCRIPTION"

    attributes = models.JSONField(default=dict)
    asset = models.FileField(upload_to=get_upload_path, max_length=800)
    user = models.ForeignKey("db.User", on_delete=models.CASCADE, null=True, related_name="assets")
    workspace = models.ForeignKey("db.Workspace", on_delete=models.CASCADE, null=True, related_name="assets")
    draft_issue = models.ForeignKey("db.DraftIssue", on_delete=models.CASCADE, null=True, related_name="assets")
    project = models.ForeignKey("db.Project", on_delete=models.CASCADE, null=True, related_name="assets")
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE, null=True, related_name="assets")
    agent_run = models.ForeignKey(
        "db.AgentRun", on_delete=models.RESTRICT, null=True, blank=True, related_name="artifacts"
    )
    comment = models.ForeignKey("db.IssueComment", on_delete=models.CASCADE, null=True, related_name="assets")
    page = models.ForeignKey("db.Page", on_delete=models.CASCADE, null=True, related_name="assets")
    entity_type = models.CharField(max_length=255, null=True, blank=True)
    entity_identifier = models.CharField(max_length=255, null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)
    external_id = models.CharField(max_length=255, null=True, blank=True)
    external_source = models.CharField(max_length=255, null=True, blank=True)
    size = models.FloatField(default=0)
    is_uploaded = models.BooleanField(default=False)
    storage_metadata = models.JSONField(default=dict, null=True, blank=True)

    class Meta:
        verbose_name = "File Asset"
        verbose_name_plural = "File Assets"
        db_table = "file_assets"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["entity_type"], name="asset_entity_type_idx"),
            models.Index(fields=["entity_identifier"], name="asset_entity_identifier_idx"),
            models.Index(fields=["entity_type", "entity_identifier"], name="asset_entity_idx"),
            models.Index(fields=["asset"], name="asset_asset_idx"),
        ]

    def save(self, *args, **kwargs):
        from .issue import Issue, IssueComment

        issue_id = self.issue_id or None
        if issue_id is None and self.comment_id:
            issue_id = IssueComment.all_objects.filter(pk=self.comment_id).values_list("issue_id", flat=True).first()
        if issue_id is None:
            return super().save(*args, **kwargs)
        with transaction.atomic():
            Issue.all_objects.select_for_update().get(pk=issue_id)
            previous = (
                FileAsset.all_objects.filter(pk=self.pk)
                .values("is_uploaded", "is_deleted", "deleted_at", "issue_id", "comment_id")
                .first()
            )
            super().save(*args, **kwargs)
            kind = None
            if self.is_deleted or self.deleted_at:
                if previous and not previous["is_deleted"] and not previous["deleted_at"]:
                    kind = "attachment.deleted"
            elif self.is_uploaded and (
                previous is None
                or not previous["is_uploaded"]
                or previous["is_deleted"]
                or previous["deleted_at"] is not None
                or previous["issue_id"] != self.issue_id
                or previous["comment_id"] != self.comment_id
            ):
                kind = "attachment.uploaded"
            if kind:
                from plane.coordination.changes import emit_task_change

                emit_task_change(
                    issue_id,
                    kind,
                    actor=self.updated_by or self.created_by,
                    payload={"asset_id": str(self.pk), "comment_id": str(self.comment_id) if self.comment_id else None},
                )

    def __str__(self):
        return str(self.asset)

    @property
    def asset_url(self):
        if (
            self.entity_type == self.EntityTypeContext.WORKSPACE_LOGO
            or self.entity_type == self.EntityTypeContext.USER_AVATAR
            or self.entity_type == self.EntityTypeContext.USER_COVER
            or self.entity_type == self.EntityTypeContext.PROJECT_COVER
        ):
            return f"/api/assets/v2/static/{self.id}/"

        if self.entity_type == self.EntityTypeContext.ISSUE_ATTACHMENT:
            return f"/api/assets/v2/workspaces/{self.workspace.slug}/projects/{self.project_id}/issues/{self.issue_id}/attachments/{self.id}/"  # noqa: E501

        if self.entity_type in [
            self.EntityTypeContext.ISSUE_DESCRIPTION,
            self.EntityTypeContext.COMMENT_DESCRIPTION,
            self.EntityTypeContext.PAGE_DESCRIPTION,
            self.EntityTypeContext.DRAFT_ISSUE_DESCRIPTION,
        ]:
            return f"/api/assets/v2/workspaces/{self.workspace.slug}/projects/{self.project_id}/{self.id}/"

        return None


class AttachmentReference(BaseModel):
    """Portable link to a work item attachment. Never distribute its storage key or asset ID."""

    asset = models.OneToOneField(FileAsset, on_delete=models.CASCADE, related_name="attachment_reference")

    class Meta:
        db_table = "attachment_references"

    @staticmethod
    def eligible_assets(workspace_id):
        return FileAsset.objects.select_related("project", "issue").filter(
            workspace_id=workspace_id,
            project__workspace_id=workspace_id,
            project__archived_at__isnull=True,
            project__deleted_at__isnull=True,
            issue__workspace_id=workspace_id,
            issue__project_id=models.F("project_id"),
            issue__deleted_at__isnull=True,
            issue__archived_at__isnull=True,
            issue__is_draft=False,
            entity_type=FileAsset.EntityTypeContext.ISSUE_ATTACHMENT,
            is_uploaded=True,
            is_deleted=False,
            is_archived=False,
        )

    def path(self, workspace_slug):
        return f"/{workspace_slug}/file-references/{self.pk}/"
