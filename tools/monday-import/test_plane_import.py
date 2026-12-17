"""Run with Django's test runner, not against a working Plane database."""

import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import destination
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from migrate import parser
from plane.db.models import (
    FileAsset,
    Issue,
    IssueComment,
    IssueType,
    Module,
    Notification,
    Project,
    ProjectExecutionPolicy,
    ProjectMember,
    State,
    User,
    WorkItemContract,
    Workspace,
    WorkspaceMember,
)
from plane.db.models.coordination import CoordinationEvent
from plane.db.models.issue_type import ProjectIssueType
from plane.db.models.project import ROLE, ProjectNetwork
from plane.db.models.state import DEFAULT_STATES
from source import ImportProblem
from test_migration import CONTENTS, pilot


def seed():
    owner = User.objects.create(email="owner@example.org", username="pilot-owner", display_name="Pilot Owner")
    writer = User.objects.create(email="writer@example.org", username="pilot-writer", display_name="Writer")
    workspace = Workspace.objects.create(slug="pilot", name="Pilot", owner=owner)
    project = Project.objects.create(
        workspace=workspace,
        identifier="PILOT",
        name="Import pilot",
        network=ProjectNetwork.SECRET.value,
        module_view=True,
    )
    for user, role in ((owner, ROLE.ADMIN.value), (writer, ROLE.MEMBER.value)):
        WorkspaceMember.objects.create(workspace=workspace, member=user, role=role)
        ProjectMember.objects.create(project=project, member=user, role=role)
    for state in DEFAULT_STATES:
        if state["group"] != "triage":
            State.objects.create(project=project, **state)
    kind = IssueType.objects.create(workspace=workspace, name="Work Item", is_default=True)
    ProjectIssueType.objects.create(project=project, issue_type=kind)
    return project


def arguments(folder, project):
    return [
        str(folder),
        "--workspace",
        project.workspace.slug,
        "--project",
        str(project.pk),
        "--operator",
        project.workspace.owner.email,
    ]


class Storage:
    aws_storage_bucket_name = "test"

    def __init__(self):
        self.objects = {}
        self.s3_client = self

    def upload_file(self, file, path, *args, **kwargs):
        self.objects[path] = file.read()
        return True

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        del self.objects[Key]


class AttachmentPreflightTests(SimpleTestCase):
    def test_file_types_do_not_require_the_host_mime_database(self):
        types = {
            "DOCX": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "7z": "application/x-7z-compressed",
            "log": "text/plain",
        }
        with patch.object(destination.mimetypes, "guess_type", return_value=(None, None)):
            for suffix, mime in types.items():
                attrs = destination.attachment_attrs({"id": "test", "name": f"report.{suffix}", "file_size": 1})
                self.assertEqual(attrs["type"], mime)

    @override_settings(FILE_SIZE_LIMIT=1024, ATTACHMENT_SIZE_LIMIT=2048)
    def test_html_report_uses_work_item_limit(self):
        asset = {"id": "test", "name": "report.html", "file_size": 2048}
        self.assertEqual(
            destination.attachment_attrs(asset),
            {"name": "report.html", "size": 2048, "type": "text/html"},
        )
        with self.assertRaisesRegex(ImportProblem, "ATTACHMENT_SIZE_LIMIT"):
            destination.attachment_attrs({**asset, "file_size": 2049})


class PlaneImportTests(TransactionTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.plan = pilot(self.folder)
        self.project = seed()
        self.args = arguments(self.folder, self.project)
        self.storage = Storage()
        storage_patch = patch.object(destination, "S3Storage", return_value=self.storage)
        storage_patch.start()
        self.addCleanup(storage_patch.stop)

    def invoke(self, command, *extra):
        args = parser().parse_args([command, *self.args, *extra])
        return destination.run(args, self.plan)

    def test_import_history_without_agent_or_notification_fanout(self):
        proof = self.invoke("check")
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(Module.objects.exists())
        self.assertFalse(self.storage.objects)
        self.invoke("apply", "--confirm", proof["confirm"])
        self.assertEqual(self.invoke("verify")["status"], "verified")
        self.assertEqual(WorkItemContract.objects.filter(status="manual").count(), 2)
        self.assertFalse(CoordinationEvent.objects.exists())
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(Issue.objects.get(external_id="101").parent.external_id, "100")
        self.assertEqual(Issue.objects.get(external_id="100").completed_at.year, 2024)
        reply = IssueComment.objects.get(external_id="402")
        self.assertEqual(reply.parent.external_id, "401")
        self.assertEqual(reply.actor.email, "writer@example.org")
        self.assertEqual(reply.created_at.year, 2024)
        asset = FileAsset.objects.get()
        self.assertEqual(asset.created_at.year, 2024)
        self.assertIn(f'<a href="{asset.asset_url}">note.txt</a>', reply.comment_html)
        self.assertNotIn("data-monday-asset", reply.comment_html)
        self.assertEqual(list(self.storage.objects.values()), [CONTENTS])
        with self.assertRaisesRegex(ImportProblem, "not empty"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertEqual(Issue.objects.count(), 2)
        self.storage.objects[FileAsset.objects.get().asset.name] = b"broken"
        with self.assertRaisesRegex(ImportProblem, "different contents"):
            self.invoke("verify")

    def test_invalid_confirmation_and_modified_input_do_not_write(self):
        proof = self.invoke("check")
        self.plan["rows"][0]["name"] = "replacement"
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(self.storage.objects)

    def test_change_in_policy_after_preview_stops_import(self):
        proof = self.invoke("check")
        ProjectExecutionPolicy.objects.create(project=self.project, enabled=True, default_mode="agent")
        with self.assertRaisesRegex(ImportProblem, "Disable agent"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())

    def test_change_in_audience_invalidates_confirmation(self):
        self.plan["board_kind"] = "public"
        proof = self.invoke("check")
        Project.objects.filter(pk=self.project.pk).update(network=ProjectNetwork.PUBLIC.value)
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(self.storage.objects)

    def test_concurrent_apply_of_same_board_is_refused_before_upload(self):
        proof = self.invoke("check")
        other = connection.copy()
        self.addCleanup(other.close)
        other.set_autocommit(False)
        self.addCleanup(other.rollback)
        with other.cursor() as cursor:
            destination.lock_board(cursor, self.project.workspace_id, self.plan["source"])
        with self.assertRaisesRegex(ImportProblem, "already being imported"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(self.storage.objects)

    def test_verify_checks_attachment_metadata_and_displayed_comment(self):
        proof = self.invoke("check")
        self.invoke("apply", "--confirm", proof["confirm"])
        asset = FileAsset.objects.get()
        FileAsset.objects.filter(pk=asset.pk).update(size=0)
        with self.assertRaisesRegex(ImportProblem, "Attachment mismatch"):
            self.invoke("verify")
        FileAsset.objects.filter(pk=asset.pk).update(size=asset.size)
        reply = IssueComment.objects.get(external_id="402")
        type(reply.description).objects.filter(pk=reply.description_id).update(description_html="<p>Changed</p>")
        with self.assertRaisesRegex(ImportProblem, "Comment mismatch"):
            self.invoke("verify")

    def test_unmapped_people_and_overexposure_are_blocked(self):
        ProjectMember.objects.filter(project=self.project, member__email="writer@example.org").update(is_active=False)
        self.plan["rows"][0]["state"] = "Waiting"
        with self.assertRaisesRegex(ImportProblem, "active project member") as error:
            self.invoke("check")
        self.assertIn("Waiting", str(error.exception))
        Project.objects.filter(pk=self.project.pk).update(network=ProjectNetwork.PUBLIC.value)
        with self.assertRaisesRegex(ImportProblem, "private project"):
            self.invoke("check")

    def test_upload_mismatch_rolls_back_whole_board_and_only_staged_files(self):
        proof = self.invoke("check")
        self.storage.objects["existing"] = b"preserve"
        failed = patch.object(self.storage, "get_object", return_value={"Body": io.BytesIO(b"short")})
        with failed, self.assertRaisesRegex(ImportProblem, "different contents"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(Module.objects.exists())
        self.assertFalse(IssueComment.objects.exists())
        self.assertFalse(WorkItemContract.objects.exists())
        self.assertEqual(self.storage.objects, {"existing": b"preserve"})
        self.invoke("apply", "--confirm", proof["confirm"])
        self.assertEqual(Issue.objects.count(), 2)
