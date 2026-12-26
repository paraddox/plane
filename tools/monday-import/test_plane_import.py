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
from django.core import mail, signing
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django.utils.http import urlsafe_base64_decode
from migrate import execute, parser
from plane.db.models import (
    AttachmentReference,
    EmailNotificationLog,
    FileAsset,
    Issue,
    IssueAssignee,
    IssueComment,
    IssueLabel,
    IssueRelation,
    IssueSubscriber,
    IssueType,
    Label,
    Module,
    ModuleIssue,
    Notification,
    Profile,
    Project,
    ProjectAccessRequest,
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
from planning import build_plan, mapping
from rest_framework.test import APIClient
from source import ImportProblem, dump, read
from test_access import access_for, person
from test_migration import CONTENTS, column, pilot
from test_migration import setUpModule as setUpModule

EXCLUDED_BOARDS = (
    ("CRM", "Contacts", "archive-only"),
    ("Projects", "Budget Plan", "archive-only"),
    ("Projects", "Product Budget", "archive-only"),
    ("Projects", "Time off", "archive-only"),
    ("My Team", "Capacity", "inventory-only"),
)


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

    def test_excluded_and_unclassified_snapshots_cannot_be_applied_with_a_project_confirmation(self):
        digest = execute(parser().parse_args(["check", *self.args]))["confirm"]
        path = self.folder / "snapshot.json"
        data = read(path)
        for workspace, name, reason in EXCLUDED_BOARDS:
            data["board"].update(workspace={"name": workspace}, name=name)
            path.write_text(json.dumps(data))
            with self.subTest(name=name), self.assertRaisesRegex(ImportProblem, reason):
                execute(parser().parse_args(["apply", *self.args, "--confirm", digest]))
        del data["board"]["workspace"]
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ImportProblem, "identify the Monday workspace"):
            execute(parser().parse_args(["apply", *self.args, "--confirm", digest]))
        self.assertFalse(Issue.objects.exists() or Module.objects.exists() or self.storage.objects)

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
        self.assertFalse(EmailNotificationLog.objects.exists() or mail.outbox)
        self.assertCountEqual(
            IssueSubscriber.objects.values_list("issue__external_id", "subscriber__email"),
            [("100", "owner@example.org"), ("100", "writer@example.org"), ("101", "owner@example.org")],
        )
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

    def test_only_mapped_owners_follow_future_activity_and_verify_detects_missing_subscriptions(self):
        parent, child = self.plan["rows"]
        parent["author"] = "writer@example.org"  # also assigned
        child["author"] = None  # operator records the import, not the actual author
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        subscription = IssueSubscriber.objects.get()
        self.assertEqual(subscription.subscriber.email, "writer@example.org")
        self.assertEqual(subscription.issue.external_id, "100")
        subscription.delete()
        with self.assertRaisesRegex(ImportProblem, "Subscription mismatch"):
            self.invoke("verify")

    def test_change_not_needed_requires_cancelled_group_and_has_no_completion_date(self):
        data = read(self.folder / "snapshot.json")
        data["items"][1]["column_values"][0].update(text="CNN", is_done=False)
        self.plan = build_plan(data, mapping(data))
        with self.assertRaisesRegex(ImportProblem, "Change not needed"):
            self.invoke("check")
        state = State.objects.create(project=self.project, name="Change not needed", group="completed", color="#9AA4BC")
        with self.assertRaisesRegex(ImportProblem, "cancelled"):
            self.invoke("check")
        self.assertFalse(Issue.objects.exists() or self.storage.objects)
        State.objects.filter(pk=state.pk).update(group="cancelled")
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        self.assertEqual(self.invoke("verify")["status"], "verified")
        child = Issue.objects.get(external_id="101")
        self.assertEqual(child.state_id, state.pk)
        self.assertIsNone(child.completed_at)
        self.assertIn("CNN", child.description_html)
        self.assertIsNotNone(child.parent.completed_at)

    def test_rip_cancels_only_the_item_with_a_primary_rip_status(self):
        data = read(self.folder / "snapshot.json")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"].append(column("qa", "status", "Status Task", "RIP", is_done=False))
        child["column_values"][0].update(text="RIP", is_done=False)
        self.plan = build_plan(data, mapping(data))
        state = State.objects.create(
            project=self.project, name="Abandoned or obsolete", group="started", color="#9AA4BC"
        )
        with self.assertRaisesRegex(ImportProblem, "cancelled"):
            self.invoke("check")
        State.objects.filter(pk=state.pk).update(group="cancelled")
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        self.assertEqual(self.invoke("verify")["status"], "verified")
        saved = Issue.objects.get(external_id="101")
        self.assertEqual(saved.state_id, state.pk)
        self.assertIsNone(saved.completed_at)
        self.assertIn("RIP", saved.description_html)
        self.assertEqual(saved.parent.state.name, "Done")
        self.assertIsNotNone(saved.parent.completed_at)
        self.assertIn("RIP", saved.parent.description_html)

    def test_review_states_and_qa_labels_round_trip_without_completing_work(self):
        data = read(self.folder / "snapshot.json")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "To be reviewed", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Backlog", is_done=False))
        root["column_values"].append(column("result", "status", "Test status", "Test passed", is_done=True))
        child["column_values"][0].update(text="Under review", is_done=False)
        self.plan = build_plan(data, mapping(data))
        for name in ("Awaiting review", "In review"):
            State.objects.create(project=self.project, name=name, group="started", color="#F59E0B")
        self.invoke("apply", "--confirm", self.invoke("check")["confirm"])
        self.assertEqual(self.invoke("verify")["status"], "verified")
        saved = Issue.objects.get(external_id="101")
        self.assertEqual((saved.parent.state.name, saved.state.name), ("Awaiting review", "In review"))
        self.assertIsNone(saved.completed_at)
        self.assertIsNone(saved.parent.completed_at)
        self.assertEqual(
            set(IssueLabel.objects.filter(issue=saved.parent).values_list("label__name", flat=True)),
            {"Blue", "QA: Backlog", "Test result: Test passed"},
        )
        self.assertFalse(Notification.objects.exists() or CoordinationEvent.objects.exists())

    def test_invalid_confirmation_and_modified_input_do_not_write(self):
        proof = self.invoke("check")
        self.plan["rows"][0]["name"] = "replacement"
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("apply", "--confirm", proof["confirm"])
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(self.storage.objects)

    def test_description_images_resolve_to_verified_work_item_attachments(self):
        data = read(self.folder / "snapshot.json")
        row = data["items"][0]
        row["blocks"].append({"type": "image", "content": json.dumps({"assetId": 900, "url": "private-url"})})
        row["column_values"].append(
            column(
                "doc",
                "direct_doc",
                "Document",
                "",
                value=json.dumps({"files": [{"fileType": "MONDAY_DOC_ITEM_DESCRIPTION", "objectId": "raw-metadata"}]}),
            )
        )
        self.plan = build_plan(data, mapping(data))
        proof = self.invoke("check")
        self.invoke("apply", "--confirm", proof["confirm"])
        self.assertEqual(self.invoke("verify")["status"], "verified")
        issue = Issue.objects.get(external_id="100")
        asset = FileAsset.objects.get()
        self.assertIn(f'<a href="{asset.asset_url}">note.txt</a>', issue.description_html)
        self.assertNotRegex(issue.description_html, "data-monday-asset|private-url|raw-metadata")
        self.assertFalse(Notification.objects.exists() or CoordinationEvent.objects.exists())
        Issue.objects.filter(pk=issue.pk).update(description_html="<p>missing</p>")
        with self.assertRaisesRegex(ImportProblem, "Work item mismatch"):
            self.invoke("verify")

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
class BatchImportTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", SECRET_KEY=settings.SECRET_KEY, ENABLE_EMAIL_PASSWORD="1"))
        self.enterContext(patch.object(destination, "S3Storage", return_value=Storage()))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.folder / "links.json"
        self.first = seed()
        workspace = self.first.workspace
        self.second = Project.objects.create(
            workspace=workspace,
            identifier="SECOND",
            name="Second",
            network=ProjectNetwork.SECRET.value,
            module_view=True,
        )
        ProjectMember.objects.create(project=self.second, member=workspace.owner, role=ROLE.ADMIN.value)
        ProjectIssueType.objects.create(project=self.second, issue_type=IssueType.objects.get(workspace=workspace))
        for state in DEFAULT_STATES:
            if state["group"] != "triage":
                State.objects.create(project=self.second, **state)
        Instance.objects.create(instance_id="pilot", is_setup_done=True, last_checked_at=timezone.now())
        self.projects = {"42": self.first, "43": self.second}
        self.batch = {"projects": {}}
        for board, project in self.projects.items():
            path = self.folder / board
            pilot(path)
            data = read(path / "snapshot.json")
            data["board"]["id"] = board
            root, child = data["items"]
            root["board"]["id"] = board
            if board == "43":
                root["id"], child["id"] = "200", "201"
                child["parent_item"]["id"] = "200"
                for post in root["updates"]:
                    post["item_id"] = "200"
                next(c for c in root["column_values"] if c["id"] == "dep")["linked_item_ids"] = ["201"]
            root["column_values"].append(
                column("other", "board_relation", "Related", "", linked_item_ids=["200" if board == "42" else "100"])
            )
            data["users"]["3"] = {"id": "3", "name": "Shared member", "email": "shared@example.org"}
            child["creator_id"] = "3"
            self.save_snapshot(board, data)
            self.batch["projects"][board] = {"project": str(project.pk), "members": ["1", "2", "3"]}
        dump(self.folder / "batch.json", self.batch)
        self.enterContext(patch("celery.app.task.Task.apply_async", side_effect=AssertionError("unexpected job")))

    def save_snapshot(self, board, data):
        path = self.folder / board
        (path / "snapshot.json").write_text(json.dumps(data))
        (path / "mapping.json").write_text(json.dumps(mapping(data)))

    def invoke(self, command, *extra):
        args = [command, str(self.folder), "--workspace", "pilot", "--operator", "owner@example.org"]
        if command.endswith("members"):
            args.extend(["--email-domain", "example.org"])
        if command == "provision-members":
            args.extend(["--output", str(self.output)])
        return execute(parser().parse_args([*args, *extra]))

    def provision(self):
        return self.invoke("provision-members", "--confirm", self.invoke("check-members")["confirm"])

    def load_boards(self):
        self.provision()
        for board, project in self.projects.items():
            args = arguments(self.folder / board, project)
            proof = execute(parser().parse_args(["check", *args]))
            execute(parser().parse_args(["apply", *args, "--confirm", proof["confirm"]]))

    def permissions(self, *, reference=False):
        if reference:
            data = read(self.folder / "43" / "snapshot.json")
            data["files"] = {}
            for item in data["items"]:
                item["assets"] = []
                item["column_values"] = [c for c in item["column_values"] if c["type"] != "file"]
                for post in item["updates"]:
                    post["body"] = '<p>See <img data-asset_id="900" src="https://invalid.example/private"></p>'
                    post["assets"] = []
                    for reply in post["replies"]:
                        reply["assets"] = []
            self.save_snapshot("43", data)
        for entry in self.batch["projects"].values():
            del entry["members"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        return access_for({k: read(self.folder / k / "snapshot.json") for k in self.projects})

    def test_permission_roster_includes_non_authors_and_preserves_exact_roles_in_receipt(self):
        permissions = self.permissions()
        permissions["users"]["4"] = person("4")
        permissions["boards"]["42"]["owners"].append("4")
        permissions["boards"]["43"]["subscribers"].append("4")
        permissions["boards"]["43"]["subscribers"].remove("3")
        dump(self.folder / "access.json", permissions)
        proof = self.invoke("check-members")
        self.assertEqual(proof["people"]["4"]["project_roles"], {"42": "admin", "43": "member"})
        self.assertEqual(proof["people"]["3"]["boards"], ["42"])
        self.assertEqual(self.provision()["links"], 2)
        user = User.objects.get(email="member4@example.org")
        self.assertEqual(WorkspaceMember.objects.get(member=user).role, ROLE.MEMBER.value)
        self.assertEqual(ProjectMember.objects.get(member=user, project=self.first).role, ROLE.ADMIN.value)
        self.assertEqual(ProjectMember.objects.get(member=user, project=self.second).role, ROLE.MEMBER.value)
        refresh = ["refresh-activations", str(self.output), "--output", str(self.folder / "refresh.json")]
        self.assertEqual(execute(parser().parse_args(refresh))["links"], 2)
        self.assertFalse(mail.outbox or Notification.objects.exists())

    def test_carry_unclaimed_pilot_account_only_with_reviewed_receipt_and_grants(self):
        permissions = self.permissions()
        permissions["users"]["4"] = person("4")
        permissions["boards"]["42"]["owners"].append("4")
        permissions["boards"]["43"]["subscribers"].append("4")
        dump(self.folder / "access.json", permissions)
        workspace = self.first.workspace
        prior = Project.objects.create(workspace=workspace, identifier="OLD", name="Earlier project")
        user = User(email="member4@example.org", username="prior", display_name="Pilot member")
        user.set_unusable_password()
        user.save()
        Profile.objects.create(user=user)
        WorkspaceMember.objects.create(workspace=workspace, member=user, role=ROLE.MEMBER.value)
        ProjectMember.objects.create(project=prior, member=user, role=ROLE.MEMBER.value)
        previous = self.folder / "pilot-links.json"
        receipt = signing.Signer(salt="monday-import.accounts").sign_object(
            {"project": str(prior.pk), "users": {str(user.pk): user.email}}
        )
        dump(previous, {"receipt": receipt, "accounts": [{"email": "other@example.org"}]})
        option = ["--previous-activations", str(previous)]
        ordinary = self.invoke("check-members")
        proof = self.invoke("check-members", *option)
        self.assertEqual((ordinary["new_accounts"], ordinary["renewed_users"]), (1, []))
        self.assertEqual((proof["new_accounts"], proof["renewed_users"]), (1, ["4"]))
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("provision-members", *option, "--confirm", ordinary["confirm"])
        memberships = ProjectMember.objects.filter(member=user)
        memberships.update(role=ROLE.ADMIN.value)
        self.assertEqual(self.invoke("check-members", *option)["renewed_users"], [])
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("provision-members", *option, "--confirm", proof["confirm"])
        memberships.update(role=ROLE.MEMBER.value)
        result = self.invoke("provision-members", *option, "--confirm", proof["confirm"])
        self.assertEqual(result["links"], 2)
        self.assertEqual(
            {entry["email"] for entry in read(self.output)["accounts"]}, {"shared@example.org", user.email}
        )
        refresh = ["refresh-activations", str(self.output), "--output", str(self.folder / "renewed.json")]
        self.assertEqual(execute(parser().parse_args(refresh))["links"], 2)
        memberships.filter(project=prior).update(is_active=False)
        refresh[-1] = str(self.folder / "changed.json")
        self.assertEqual(execute(parser().parse_args(refresh))["skipped"], 1)
        self.assertFalse(mail.outbox or Notification.objects.exists())

    def test_unconfirmed_accounts_need_explicit_review_and_grants_bind_to_roles(self):
        permissions = self.permissions()
        permissions["users"]["3"]["is_email_confirmed"] = False
        path = self.folder / "access.json"
        dump(path, permissions)
        proof = self.invoke("check-members")
        self.assertEqual(proof["unconfirmed_emails"], ["3"])
        with self.assertRaisesRegex(ImportProblem, "unconfirmed"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        self.batch["reviewed_unconfirmed"] = ["3"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        permissions["boards"]["42"]["owners"].append("3")
        path.write_text(json.dumps(permissions))
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        self.assertFalse(self.output.exists() or User.objects.filter(email="shared@example.org").exists())

    def test_content_check_revalidates_all_project_roles_including_non_authors(self):
        permissions = self.permissions()
        permissions["users"]["4"] = person("4")
        permissions["boards"]["42"]["subscribers"].append("4")
        dump(self.folder / "access.json", permissions)
        self.provision()
        args = arguments(self.folder / "42", self.first)
        proof = execute(parser().parse_args(["check", *args]))
        member = ProjectMember.objects.filter(project=self.first, member__email="member4@example.org")
        member.update(role=ROLE.ADMIN.value)
        with self.assertRaisesRegex(ImportProblem, "project audience"):
            execute(parser().parse_args(["apply", *args, "--confirm", proof["confirm"]]))
        member.update(is_active=False)
        with self.assertRaisesRegex(ImportProblem, "project audience"):
            execute(parser().parse_args(["check", *args]))
        self.assertFalse(Issue.objects.exists())

    def test_viewers_from_both_domains_become_members_and_invites_stay_manual(self):
        permissions = self.permissions()
        permissions["email_domains"].append("other.org")
        for key in ("1", "2", "3"):
            permissions["users"][key]["kind"] = "view_only"
        permissions["users"]["3"]["email"] = "shared@other.org"
        for board in self.projects:
            data = read(self.folder / board / "snapshot.json")
            data["users"]["3"]["email"] = "shared@other.org"
            self.save_snapshot(board, data)
        dump(self.folder / "access.json", permissions)
        with self.assertRaisesRegex(ImportProblem, "domain"):
            self.invoke("check-members")
        extra = ["--email-domain", "OTHER.org"]
        proof = self.invoke("check-members", *extra)
        self.assertEqual(proof["viewer_members"], ["2", "3"])
        self.assertEqual(proof["new_accounts"], 1)
        self.assertEqual(proof["new_memberships"], 3)
        self.assertEqual(proof["withheld"], [])
        self.assertEqual(proof["text_only"]["assignments"], 0)
        self.assertNotIn("1", proof["people"])
        with self.assertRaisesRegex(ImportProblem, "domain"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        self.assertFalse(self.output.exists())
        result = self.invoke("provision-members", *extra, "--confirm", proof["confirm"])
        self.assertEqual(result["links"], 1)
        self.assertEqual([u["email"] for u in read(self.output)["accounts"]], ["shared@other.org"])
        self.assertEqual(WorkspaceMember.objects.filter(role=ROLE.MEMBER.value).count(), 2)
        self.assertEqual(ProjectMember.objects.filter(role=ROLE.MEMBER.value).count(), 4)
        self.assertEqual(
            ProjectMember.objects.filter(member=self.first.workspace.owner, role=ROLE.ADMIN.value).count(), 2
        )
        self.assertFalse(mail.outbox or Notification.objects.exists())
        self.assertEqual(WorkspaceMemberInvite.objects.count() + ProjectMemberInvite.objects.count(), 0)
        for board, project in self.projects.items():
            args = arguments(self.folder / board, project)
            proof = execute(parser().parse_args(["check", *args]))
            execute(parser().parse_args(["apply", *args, "--confirm", proof["confirm"]]))
            self.assertEqual(execute(parser().parse_args(["verify", *args]))["status"], "verified")
        self.assertEqual(Issue.objects.filter(created_by__email="shared@other.org").count(), 2)
        self.assertEqual(IssueAssignee.objects.filter(assignee__email="writer@example.org").count(), 2)

    def test_excluded_viewer_requires_review_and_existing_operator_stays_admin(self):
        permissions = self.permissions()
        permissions["users"]["1"]["kind"] = "view_only"
        permissions["users"]["3"]["kind"] = "view_only"
        dump(self.folder / "access.json", permissions)
        original = self.invoke("check-members")
        self.batch["excluded_users"] = ["3"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("provision-members", "--confirm", original["confirm"])
        proof = self.invoke("check-members")
        self.assertEqual(proof["withheld"], ["3"])
        self.assertIn("excluded_by_operator", proof["access_review"]["42"]["3"])
        self.assertEqual(proof["new_accounts"], 0)
        self.assertEqual(proof["text_only"]["work_item_authors"], 2)
        self.assertNotIn("1", proof["people"])
        with self.assertRaisesRegex(ImportProblem, "withheld"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        self.batch["reviewed_withheld"] = ["3"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        self.load_boards()
        self.assertFalse(User.objects.filter(email="shared@example.org").exists())
        self.assertEqual(
            ProjectMember.objects.filter(member=self.first.workspace.owner, role=ROLE.ADMIN.value).count(), 2
        )
        self.assertIn("Shared member (3)", Issue.objects.get(external_id="101").description_html)

    def test_misspelled_exclusions_and_excluding_the_operator_stop_the_preview(self):
        permissions = self.permissions()
        dump(self.folder / "access.json", permissions)
        for excluded in (["999"], ["1"], "3", [3]):
            with self.subTest(excluded=excluded), self.assertRaisesRegex(ImportProblem, "excluded_users"):
                self.batch["excluded_users"] = excluded
                (self.folder / "batch.json").write_text(json.dumps(self.batch))
                self.invoke("check-members")

    def test_exclusions_cannot_be_ignored_without_the_permission_snapshot(self):
        self.batch["excluded_users"] = ["3"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        with self.assertRaisesRegex(ImportProblem, "excluded_users requires"):
            self.invoke("check-members")
        self.assertFalse(self.output.exists() or User.objects.filter(email="shared@example.org").exists())

    def test_reference_requires_the_verified_source_and_stores_only_one_copy(self):
        dump(self.folder / "access.json", self.permissions(reference=True))
        self.provision()
        args = arguments(self.folder / "43", self.second)
        with self.assertRaisesRegex(ImportProblem, "source for attachment"):
            execute(parser().parse_args(["check", *args]))
        for board, project in self.projects.items():
            params = arguments(self.folder / board, project)
            proof = execute(parser().parse_args(["check", *params]))
            execute(parser().parse_args(["apply", *params, "--confirm", proof["confirm"]]))
            self.assertEqual(execute(parser().parse_args(["verify", *params]))["status"], "verified")
        self.assertEqual(FileAsset.objects.count(), 1)
        link = AttachmentReference.objects.get()
        self.assertEqual(link.asset.project, self.first)
        for comment in IssueComment.objects.filter(project=self.second, parent=None):
            self.assertIn(f'href="{link.path("pilot")}"', comment.comment_html)
            self.assertNotRegex(comment.comment_html, "private|note.txt|signed|Unavailable")
        self.assertEqual(self.invoke("check-links")["status"], "ready")
        FileAsset.objects.update(is_deleted=True)
        with self.assertRaisesRegex(ImportProblem, "source for attachment"):
            execute(parser().parse_args(["verify", *args]))

    def test_reference_authorizes_each_open_download_and_project_request(self):
        self.load_boards()
        asset = FileAsset.objects.get(project=self.first)
        client = APIClient()
        owner = self.first.workspace.owner
        client.force_authenticate(owner)
        base = f"/api/workspaces/pilot/projects/{self.first.pk}"
        create = f"{base}/issues/{asset.issue_id}/attachments/{asset.pk}/reference/"
        result = client.post(create, {}, format="json")
        self.assertEqual(result.status_code, 200, result.content)
        path = result.json()["path"]
        self.assertNotIn(str(asset.pk), path)
        self.assertEqual(client.post(create, {}, format="json").json()["path"], path)
        self.assertEqual(AttachmentReference.objects.count(), 1)
        url = f"/api/workspaces/pilot/file-references/{AttachmentReference.objects.get().pk}/"
        download = url + "?download"
        self.assertEqual(client.get(url).json()["name"], "note.txt")
        self.assertEqual(client.post(url, {}, format="json").status_code, 409)
        writer = User.objects.get(email="writer@example.org")
        client.force_authenticate(writer)
        membership = ProjectMember.objects.filter(member=writer, project=self.first)
        membership.update(is_active=False)
        self.assertEqual(client.post(create, {}, format="json").status_code, 404)
        self.assertEqual(client.get(url).json(), {"restricted": True, "requested": False})
        self.assertEqual(client.get(download).status_code, 403)
        for _ in range(2):
            self.assertEqual(client.post(url, {}, format="json").json(), {"restricted": True, "requested": True})
        self.assertEqual(ProjectAccessRequest.objects.count(), 1)
        self.assertFalse(membership.get().is_active)
        requests = f"{base}/access-requests/"
        self.assertEqual(client.get(requests).status_code, 403)
        client.force_authenticate(owner)
        (row,) = client.get(requests).json()
        self.assertEqual(row["member_id"], str(writer.pk))
        self.assertEqual(client.delete(f"{requests}{row['id']}/").status_code, 204)
        self.assertFalse(ProjectAccessRequest.objects.exists())
        client.force_authenticate(writer)
        membership.update(is_active=True, role=ROLE.GUEST.value)
        self.assertTrue(client.get(url).json()["restricted"])
        membership.update(role=ROLE.MEMBER.value)
        with patch("plane.app.views.asset.reference.S3Storage") as storage:
            sign = storage.return_value.generate_presigned_url
            sign.return_value = "https://example.org/download"
            response = client.get(download)
            self.assertEqual(response.status_code, 302)
            self.assertIn("no-store", response.headers["Cache-Control"])
            membership.update(is_active=False)
            self.assertEqual(client.get(download).status_code, 403)
            sign.assert_called_once()
        WorkspaceMember.objects.filter(member=writer).update(is_active=False)
        self.assertEqual(client.get(url).status_code, 404)
        self.assertEqual(client.post(url, {}, format="json").status_code, 404)
        client.force_authenticate(owner)
        FileAsset.objects.filter(pk=asset.pk).update(is_deleted=True)
        self.assertEqual(client.get(url).status_code, 404)

    def test_project_request_stays_pending_until_role_allows_project_access(self):
        project = self.first
        writer = User.objects.get(email="writer@example.org")
        membership = ProjectMember.objects.get(project=project, member=writer)
        ProjectMember.objects.filter(pk=membership.pk).update(is_active=False)
        requester = WorkspaceMember.objects.get(workspace=project.workspace, member=writer)
        ProjectAccessRequest.objects.create(project=project, requester=requester)
        client = APIClient()
        client.force_authenticate(project.workspace.owner)
        base = f"/api/workspaces/pilot/projects/{project.pk}"
        payload = {"members": [{"member_id": str(writer.pk), "role": ROLE.GUEST.value}]}
        with patch("plane.app.views.project.member.project_add_user_email.delay"):
            result = client.post(f"{base}/members/", payload, format="json")
        self.assertEqual(result.status_code, 201, result.content)
        self.assertEqual(len(client.get(f"{base}/access-requests/").json()), 1)
        result = client.patch(f"{base}/members/{membership.pk}/", {"role": ROLE.MEMBER.value}, format="json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(client.get(f"{base}/access-requests/").json(), [])
        self.assertFalse(ProjectAccessRequest.objects.filter(project=project, requester=requester).exists())

    def test_explicit_member_grants_reuse_users_and_only_create_one_activation(self):
        proof = self.invoke("check-members")
        self.assertEqual(proof["new_accounts"], 1)
        self.assertEqual(proof["new_memberships"], 3)
        self.assertEqual(User.objects.count(), 2)
        self.assertFalse(self.output.exists())
        result = self.invoke("provision-members", "--confirm", proof["confirm"])
        self.assertEqual(result["links"], 1)
        self.assertEqual(WorkspaceMember.objects.count(), 3)
        self.assertEqual(ProjectMember.objects.count(), 6)
        self.assertEqual(WorkspaceMemberInvite.objects.count() + ProjectMemberInvite.objects.count(), 0)
        self.assertFalse(mail.outbox or Issue.objects.exists() or Notification.objects.exists())
        user = User.objects.get(email="shared@example.org")
        self.assertFalse(user.has_usable_password())
        self.assertTrue(user.profile.is_onboarded)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual([u["email"] for u in read(self.output)["accounts"]], [user.email])
        self.assertEqual(self.invoke("check-members")["new_memberships"], 0)
        command = ["refresh-activations", str(self.output), "--output", str(self.folder / "refresh.json")]
        self.assertEqual(execute(parser().parse_args(command))["links"], 1)
        ProjectMember.objects.filter(project=self.second, member=user).update(role=ROLE.ADMIN.value)
        self.assertEqual(execute(parser().parse_args(command))["skipped"], 1)

    def test_member_grants_must_be_explicit_and_confirmation_binds_project_audience(self):
        path = self.folder / "batch.json"
        proof = self.invoke("check-members")
        self.batch["projects"]["43"]["members"].remove("3")
        path.write_text(json.dumps(self.batch))
        with self.assertRaisesRegex(ImportProblem, "approved"):
            self.invoke("check-members")
        data = read(self.folder / "43" / "mapping.json")
        data["users"]["3"] = None
        (self.folder / "43" / "mapping.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.invoke("check-members")["different_members"], [["42", "43"]])
        self.provision()
        self.assertFalse(ProjectMember.objects.filter(project=self.second, member__email="shared@example.org").exists())

    def test_missing_linked_board_stops_membership_preflight(self):
        del self.batch["projects"]["43"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        with self.assertRaisesRegex(ImportProblem, "Missing related Monday item"):
            self.invoke("check-members")
        self.assertEqual(User.objects.count(), 2)

    def test_swapping_task_projects_stops_before_memberships_or_work_items(self):
        for board, workspace in (("42", "My Team"), ("43", "Product")):
            data = read(self.folder / board / "snapshot.json")
            data["board"].update(workspace={"name": workspace}, name="Tasks")
            self.save_snapshot(board, data)
            Project.objects.filter(pk=self.projects[board].pk).update(name=f"{workspace} Tasks")
        proof = self.invoke("check-members")
        self.assertEqual(proof["projects"]["42"]["name"], "My Team Tasks")
        self.assertEqual(proof["projects"]["43"]["name"], "Product Tasks")
        entries = self.batch["projects"]
        entries["42"]["project"], entries["43"]["project"] = entries["43"]["project"], entries["42"]["project"]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        with self.assertRaisesRegex(ImportProblem, "requires Plane project"):
            self.invoke("provision-members", "--confirm", proof["confirm"])
        with self.assertRaisesRegex(ImportProblem, "My Team Tasks"):
            execute(parser().parse_args(["check", *arguments(self.folder / "42", self.second)]))
        self.assertEqual(ProjectMember.objects.count(), 3)
        self.assertFalse(Issue.objects.exists() or self.output.exists())

    def test_excluded_board_stops_provisioning_before_any_project_grants(self):
        proof = self.invoke("check-members")
        path = self.folder / "43" / "snapshot.json"
        data = read(path)
        for workspace, name, reason in EXCLUDED_BOARDS:
            data["board"].update(workspace={"name": workspace}, name=name)
            path.write_text(json.dumps(data))
            with self.subTest(name=name), self.assertRaisesRegex(ImportProblem, reason):
                self.invoke("provision-members", "--confirm", proof["confirm"])
        self.assertEqual(User.objects.count(), 2)
        self.assertEqual(ProjectMember.objects.count(), 3)
        self.assertFalse(self.output.exists())

    def test_mismatched_monday_people_unrelated_accounts_and_stale_grants_stop_provisioning(self):
        data = read(self.folder / "43" / "snapshot.json")
        data["users"]["3"]["email"] = "other@example.org"
        self.save_snapshot("43", data)
        with self.assertRaisesRegex(ImportProblem, "Conflicting"):
            self.invoke("check-members")
        data["users"]["3"]["email"] = "shared@example.org"
        self.save_snapshot("43", data)
        User.objects.create(username="unrelated", email="shared@example.org")
        with self.assertRaisesRegex(ImportProblem, "workspace member"):
            self.invoke("check-members")
        self.assertFalse(self.output.exists())

    def test_output_failure_rolls_back_all_new_project_and_workspace_memberships(self):
        self.output.write_text("existing")
        with self.assertRaisesRegex(ImportProblem, "private activation"):
            self.provision()
        self.assertEqual(User.objects.count(), 2)
        self.assertEqual(WorkspaceMember.objects.count(), 2)
        self.assertEqual(ProjectMember.objects.count(), 3)
        self.assertEqual(self.output.read_text(), "existing")

    def test_move_requires_imported_destinations_and_keeps_unmatched_work_open(self):
        path = self.folder / "42"
        data = read(path / "snapshot.json")
        for item in data["items"]:
            item["column_values"][0].update(text="Moved to Feature Backlog", is_done=False)
        self.save_snapshot("42", data)
        config = read(path / "mapping.json")
        config["feature_backlog_moves"] = {"board_id": "43", "matches": {"100": ["200", "201"]}}
        (path / "mapping.json").write_text(json.dumps(config))
        for name, group in (("Moved", "cancelled"), ("Move review", "unstarted")):
            State.objects.create(project=self.first, name=name, group=group, color="#9AA4BC")
        self.provision()
        source = arguments(path, self.first)
        with self.assertRaisesRegex(ImportProblem, "Feature backlog"):
            execute(parser().parse_args(["check", *source]))
        self.assertFalse(Issue.objects.exists())
        for args in (arguments(self.folder / "43", self.second), source):
            proof = execute(parser().parse_args(["check", *args]))
            execute(parser().parse_args(["apply", *args, "--confirm", proof["confirm"]]))
            self.assertEqual(execute(parser().parse_args(["verify", *args]))["status"], "verified")
        parent = Issue.objects.get(project=self.first, external_id="100")
        child = Issue.objects.get(project=self.first, external_id="101")
        self.assertEqual((parent.state.name, parent.state.group, parent.completed_at), ("Moved", "cancelled", None))
        self.assertEqual(
            (child.state.name, child.state.group, child.parent_id), ("Move review", "unstarted", parent.pk)
        )
        proof = self.invoke("check-links")
        self.assertEqual((proof["pairs"], proof["missing"]), (2, 2))
        self.invoke("apply-links", "--confirm", proof["confirm"])
        self.assertEqual(self.invoke("verify-links")["missing"], 0)

    def test_reciprocal_cross_board_links_are_written_once_and_verified_independently(self):
        self.load_boards()
        proof = self.invoke("check-links")
        self.assertEqual((proof["pairs"], proof["missing"]), (1, 1))
        self.assertEqual(IssueRelation.objects.count(), 2)
        with self.assertRaisesRegex(ImportProblem, "Missing"):
            self.invoke("verify-links")
        self.invoke("apply-links", "--confirm", proof["confirm"])
        self.assertEqual(self.invoke("verify-links")["missing"], 0)
        self.assertEqual(IssueRelation.objects.count(), 3)
        self.assertFalse(Notification.objects.exists() or CoordinationEvent.objects.exists() or mail.outbox)
        for board, project in self.projects.items():
            self.assertEqual(
                execute(parser().parse_args(["verify", *arguments(self.folder / board, project)]))["status"], "verified"
            )
        with self.assertRaisesRegex(ImportProblem, "changed"):
            self.invoke("apply-links", "--confirm", proof["confirm"])
        self.invoke("apply-links", "--confirm", self.invoke("check-links")["confirm"])
        self.assertEqual(IssueRelation.objects.count(), 3)
        relation = IssueRelation.objects.get(relation_type="relates_to")
        self.assertEqual({relation.issue.external_id, relation.related_issue.external_id}, {"100", "200"})
        IssueRelation.objects.filter(pk=relation.pk).update(relation_type="duplicate")
        with self.assertRaisesRegex(ImportProblem, "relationship"):
            self.invoke("verify-links")

    def test_no_linking_to_missing_or_changed_endpoints(self):
        self.load_boards()
        proof = self.invoke("check-links")
        Issue.objects.filter(external_id="200").update(external_source="other")
        with self.assertRaisesRegex(ImportProblem, "Work item"):
            self.invoke("apply-links", "--confirm", proof["confirm"])
        self.assertEqual(IssueRelation.objects.count(), 2)

    def test_link_verification_checks_unexpected_cross_project_edges(self):
        self.load_boards()
        self.invoke("apply-links", "--confirm", self.invoke("check-links")["confirm"])
        unrelated = destination.make(
            Issue,
            self.second,
            self.second.workspace.owner,
            name="Not imported",
            external_source="other",
            external_id="200",
        )
        destination.make(
            IssueRelation,
            self.first,
            self.first.workspace.owner,
            issue=Issue.objects.get(external_id="100"),
            related_issue=unrelated,
            relation_type="relates_to",
        )
        with self.assertRaisesRegex(ImportProblem, "relationship"):
            self.invoke("verify-links")

    def test_links_between_different_project_audiences_need_explicit_pair_approval(self):
        self.load_boards()
        user = User.objects.create(username="additional", email="additional@example.org")
        WorkspaceMember.objects.create(workspace=self.first.workspace, member=user, role=ROLE.MEMBER.value)
        ProjectMember.objects.create(project=self.first, member=user, role=ROLE.MEMBER.value)
        preview = self.invoke("check-links")
        self.assertEqual(preview["approvals_needed"], [["42", "43"]])
        self.assertNotIn("confirm", preview)
        with self.assertRaisesRegex(ImportProblem, "different members"):
            self.invoke("apply-links", "--confirm", "unchecked")
        self.batch["allow_different_members"] = [["43", "42"]]
        (self.folder / "batch.json").write_text(json.dumps(self.batch))
        proof = self.invoke("check-links")
        self.invoke("apply-links", "--confirm", proof["confirm"])
        self.assertEqual(self.invoke("verify-links")["missing"], 0)

    def test_mapped_priority_labels_have_a_native_plane_association(self):
        data = read(self.folder / "42" / "snapshot.json")
        data["items"][0]["column_values"][2]["text"] = "Phase A"
        self.save_snapshot("42", data)
        path = self.folder / "42" / "mapping.json"
        config = read(path)
        config["columns"]["42"]["p"]["values"]["Phase A"] = {"label": "Phase A", "color": "#336699"}
        path.write_text(json.dumps(config))
        self.load_boards()
        label = Label.objects.get(name="Phase A")
        self.assertEqual(label.color, "#336699")
        self.assertEqual(IssueLabel.objects.get(label=label).issue.external_id, "100")
        self.assertEqual(Issue.objects.get(external_id="100").priority, "none")
        self.assertEqual(Issue.objects.get(external_id="200").priority, "high")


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
