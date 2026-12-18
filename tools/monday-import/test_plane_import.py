"""Run with Django's test runner, not against a working Plane database."""

import io
import json
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import destination
from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django.utils.http import urlsafe_base64_decode
from migrate import execute, parser
from plane.db.models import (
    FileAsset,
    Issue,
    IssueAssignee,
    IssueComment,
    IssueLabel,
    IssueRelation,
    IssueType,
    Label,
    Module,
    ModuleIssue,
    Notification,
    Profile,
    Project,
    ProjectExecutionPolicy,
    ProjectMember,
    ProjectMemberInvite,
    State,
    User,
    WorkItemContract,
    Workspace,
    WorkspaceMember,
    WorkspaceMemberInvite,
)
from plane.db.models.coordination import CoordinationEvent
from plane.db.models.issue_type import ProjectIssueType
from plane.db.models.project import ROLE, ProjectNetwork
from plane.db.models.state import DEFAULT_STATES
from plane.license.models import Instance
from source import ImportProblem, read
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

    def test_verify_requires_original_parents_even_when_external_ids_are_null(self):
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        owner = self.project.workspace.owner
        issue = Issue.objects.get(external_id="100")
        local = destination.make(Issue, self.project, owner, name="Local item")
        Issue.objects.filter(pk=issue.pk).update(parent=local)
        with self.assertRaisesRegex(ImportProblem, "Work item mismatch"):
            self.invoke("verify")
        Issue.objects.filter(pk=issue.pk).update(parent=None)
        comment = destination.make(
            IssueComment, self.project, owner, actor=owner, issue=issue, comment_html="<p>Local</p>"
        )
        IssueComment.objects.filter(external_id="400").update(parent=comment)
        with self.assertRaisesRegex(ImportProblem, "Comment mismatch"):
            self.invoke("verify")

    def test_verify_does_not_match_links_by_external_id_from_another_source(self):
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        owner = self.project.workspace.owner
        for model, link, field, key in (
            (Module, ModuleIssue, "module", "g"),
            (Label, IssueLabel, "label", "33"),
            (Issue, IssueRelation, "related_issue", "101"),
        ):
            with self.subTest(field=field):
                original = model.objects.get(external_id=key)
                other = destination.make(
                    model, self.project, owner, name="Other", external_source="other", external_id=key
                )
                links = link.objects.filter(issue__external_id="100")
                links.update(**{field: other})
                with self.assertRaisesRegex(ImportProblem, "Metadata mismatch|Relationship mismatch"):
                    self.invoke("verify")
                links.update(**{field: original})

    def test_verify_rejects_an_imported_item_missing_from_the_active_board(self):
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        Issue.objects.filter(external_id="100").update(archived_at=timezone.now().date())
        with self.assertRaisesRegex(ImportProblem, "Work item"):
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


@override_settings(WEB_URL="http://localhost", APP_BASE_URL=None)
class AccountImportTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", SECRET_KEY=settings.SECRET_KEY, ENABLE_EMAIL_PASSWORD="1"))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.output = self.folder / "links.json"
        self.real_plan = pilot(self.folder)
        self.project = seed()
        owner = self.project.workspace.owner
        owner.email = "admin@example.org"
        owner.save()
        self.args = arguments(self.folder, self.project)
        self.author = User.objects.create(username="author", display_name="Owner", email="monday-1@plane.invalid")
        WorkspaceMember.objects.create(workspace=self.project.workspace, member=self.author, role=ROLE.MEMBER.value)
        ProjectMember.objects.create(project=self.project, member=self.author, role=ROLE.MEMBER.value)
        self.writer = User.objects.get(username="pilot-writer")
        self.writer.email = "monday-2@plane.invalid"
        for user in (self.author, self.writer):
            user.set_unusable_password()
            user.save()
            Profile.objects.create(user=user)
        Instance.objects.create(instance_id="pilot", is_setup_done=True, last_checked_at=timezone.now())
        self.mapping = self.folder / "mapping.json"
        mapping = read(self.mapping)
        mapping["users"] = {"1": self.author.email, "2": self.writer.email}
        self.mapping.write_text(json.dumps(mapping))
        storage_patch = patch.object(destination, "S3Storage", return_value=Storage())
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        proof = self.invoke("check")
        self.invoke("apply", "--confirm", proof["confirm"])

    def invoke(self, command, *extra):
        return execute(parser().parse_args([command, *self.args, *extra]))

    def check(self):
        return self.invoke("check-accounts", "--email-domain", "example.org")["confirm"]

    def activate(self, digest):
        return self.invoke(
            "activate-accounts", "--email-domain", "example.org", "--confirm", digest, "--output", str(self.output)
        )

    def refresh(self):
        command = ["refresh-activations", str(self.output), "--output", str(self.folder / "new.json")]
        return execute(parser().parse_args(command))

    def test_conversion_keeps_history_and_password_setup_is_single_use_without_mail(self):
        with patch("celery.app.task.Task.apply_async", side_effect=AssertionError("unexpected background job")):
            digest = self.check()
            self.assertFalse(self.output.exists())
            self.assertEqual(User.objects.filter(email__endswith="@plane.invalid").count(), 2)
            result = self.activate(digest)
        self.assertEqual(result["links"], 2)
        self.assertNotIn("token=", json.dumps(result))
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(User.objects.count(), 3)
        self.assertEqual(Issue.objects.get(external_id="100").created_by_id, self.author.pk)
        self.assertEqual(IssueComment.objects.get(external_id="402").actor_id, self.writer.pk)
        self.assertEqual(IssueAssignee.objects.get().assignee_id, self.writer.pk)
        self.assertFalse(WorkspaceMemberInvite.objects.exists() or ProjectMemberInvite.objects.exists())
        verify = parser().parse_args(["verify", *self.args])
        self.assertEqual(destination.run(verify, self.real_plan)["status"], "verified")
        for entry in read(self.output)["accounts"]:
            url = urlsplit(entry["activation_url"])
            self.assertEqual((url.netloc, url.path), ("localhost", "/accounts/reset-password/"))
            params = parse_qs(url.query)
            user = User.objects.get(email=entry["email"])
            self.assertEqual(params["email"], [user.email])
            self.assertEqual(urlsafe_base64_decode(params["uidb64"][0]).decode(), str(user.pk))
            self.assertTrue(PasswordResetTokenGenerator().check_token(user, params["token"][0]))
            self.assertFalse(user.has_usable_password() or user.is_email_verified)
            self.assertTrue(user.profile.is_onboarded)
            self.assertEqual(user.profile.last_workspace_id, self.project.workspace_id)
        endpoint = f"/auth/reset-password/{params['uidb64'][0]}/{params['token'][0]}/"
        password = secrets.token_urlsafe()
        first = self.client.post(endpoint, {"password": password})
        self.assertIn("sign-in?success=True", first.url)
        second = self.client.post(endpoint, {"password": secrets.token_urlsafe()})
        self.assertIn("INVALID_PASSWORD_TOKEN", second.url)
        self.writer.refresh_from_db()
        self.assertTrue(self.writer.check_password(password))
        self.assertEqual(self.refresh()["links"], 1)
        self.assertEqual(read(self.folder / "new.json")["accounts"][0]["email"], "owner@example.org")
        self.assertFalse(mail.outbox)
        with self.assertRaisesRegex(ImportProblem, "Not an active project member"):
            self.activate(digest)

    def test_confirmation_binds_the_source_email_and_site(self):
        digest = self.check()
        with self.settings(APP_BASE_URL="https://other.example.org"), self.assertRaisesRegex(ImportProblem, "changed"):
            self.activate(digest)
        path = self.folder / "snapshot.json"
        snapshot = read(path)
        snapshot["users"]["1"]["email"] = "new+owner@example.org"
        path.write_text(json.dumps(snapshot))
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.activate(digest)
        self.assertFalse(self.output.exists())
        self.activate(self.check())
        url = read(self.output)["accounts"][0]["activation_url"]
        self.assertEqual(parse_qs(urlsplit(url).query)["email"], ["new+owner@example.org"])

    def test_duplicate_existing_and_unapproved_addresses_block_the_whole_batch(self):
        path = self.folder / "snapshot.json"
        snapshot = read(path)
        for email, message in (
            ("WRITER@example.org", "Duplicate"),
            ("Admin@Example.org", "already in Plane"),
            ("wrong@other.org", "domain"),
            ("", "Invalid or missing"),
        ):
            snapshot["users"]["1"]["email"] = email
            path.write_text(json.dumps(snapshot))
            with self.assertRaisesRegex(ImportProblem, message):
                self.check()
        self.assertFalse(self.output.exists())
        self.assertEqual(User.objects.filter(email__endswith="@plane.invalid").count(), 2)

    def test_never_converts_an_unrelated_or_claimed_account(self):
        mapping = read(self.mapping)
        mapping["users"]["1"], mapping["users"]["2"] = mapping["users"]["2"], mapping["users"]["1"]
        original = self.mapping.read_text()
        self.mapping.write_text(json.dumps(mapping))
        with self.assertRaisesRegex(ImportProblem, "Unexpected placeholder"):
            self.check()
        self.mapping.write_text(original)
        ProjectMember.objects.filter(member=self.author).update(role=ROLE.ADMIN.value)
        with self.assertRaisesRegex(ImportProblem, "membership or role"):
            self.check()
        ProjectMember.objects.filter(member=self.author).update(role=ROLE.MEMBER.value)
        self.author.set_password(secrets.token_urlsafe())
        self.author.save()
        with self.assertRaisesRegex(ImportProblem, "password"):
            self.check()

    def test_file_failure_rolls_back_changes_without_overwriting_an_existing_file(self):
        digest = self.check()
        self.output.write_text("preserve")
        with self.assertRaisesRegex(ImportProblem, "Cannot create"):
            self.activate(digest)
        self.assertEqual(self.output.read_text(), "preserve")
        self.output.unlink()
        with patch("accounts.os.fsync", side_effect=OSError), self.assertRaisesRegex(ImportProblem, "Cannot create"):
            self.activate(digest)
        self.assertFalse(self.output.exists())
        self.assertEqual(User.objects.filter(email__endswith="@plane.invalid").count(), 2)
        self.assertFalse(Profile.objects.filter(is_onboarded=True).exists())

    def test_refresh_rejects_an_edited_receipt(self):
        self.activate(self.check())
        previous = read(self.output)
        previous["receipt"] += "x"
        self.output.write_text(json.dumps(previous))
        with self.assertRaisesRegex(ImportProblem, "Invalid activation receipt"):
            self.refresh()
        self.assertFalse((self.folder / "new.json").exists())

    def test_refresh_skips_changed_members_without_blocking_eligible_teammates(self):
        self.activate(self.check())
        author = User.objects.filter(pk=self.author.pk)
        project_membership = ProjectMember.objects.filter(member=self.author)
        for records, changes, undo in (
            (author, {"is_active": False}, {"is_active": True}),
            (author, {"email": "changed@example.org"}, {"email": "owner@example.org"}),
            (project_membership, {"is_active": False}, {"is_active": True}),
            (project_membership, {"role": ROLE.ADMIN.value}, {"role": ROLE.MEMBER.value}),
        ):
            with self.subTest(changes=changes):
                records.update(**changes)
                try:
                    result = self.refresh()
                    self.assertEqual((result["links"], result["skipped"]), (1, 1))
                    links = read(self.folder / "new.json")["accounts"]
                    self.assertEqual([link["email"] for link in links], ["writer@example.org"])
                finally:
                    records.update(**undo)
                    (self.folder / "new.json").unlink(missing_ok=True)
        User.objects.filter(pk__in=[self.author.pk, self.writer.pk]).update(is_active=False)
        result = self.refresh()
        self.assertEqual((result["links"], result["skipped"]), (0, 2))
        self.assertFalse((self.folder / "new.json").exists())
        self.assertFalse(mail.outbox)

    def test_setup_requires_a_stable_signing_key_and_usable_password_login(self):
        with patch.dict("os.environ", SECRET_KEY=""), self.assertRaisesRegex(ImportProblem, "SECRET_KEY"):
            self.check()
        with (
            patch.dict("os.environ", ENABLE_EMAIL_PASSWORD="0"),
            self.assertRaisesRegex(ImportProblem, "password sign-in"),
        ):
            self.check()
        with self.settings(APP_BASE_URL="http://plane.example.org"), self.assertRaisesRegex(ImportProblem, "HTTPS"):
            self.check()
