"""Operator-only loader. Import this module only inside a configured Plane API environment."""

import hashlib
import json
import mimetypes
import sys
import uuid
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import connection, transaction
from plane.coordination.modes import lock_project_modes
from plane.db.models import (
    AttachmentReference,
    FileAsset,
    Issue,
    IssueAssignee,
    IssueComment,
    IssueLabel,
    IssueLink,
    IssueRelation,
    IssueSubscriber,
    IssueType,
    Label,
    Module,
    ModuleIssue,
    Project,
    ProjectExecutionPolicy,
    ProjectMember,
    State,
    WorkspaceMember,
)
from plane.db.models.coordination import CoordinationEvent
from plane.db.models.project import ROLE, ProjectNetwork
from plane.settings.storage import S3Storage
from plane.utils.path_validator import sanitize_filename
from planning import linked_comment, linked_html
from source import ImportProblem, digest, require

# The slim API image has no system MIME database for these formats.
FILE_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".7z": "application/x-7z-compressed",
    ".log": "text/plain",
}


def normal(email):
    return email.strip().casefold()


def check_length(model, field, value, context):
    limit = model._meta.get_field(field).max_length
    require(value.strip() and len(value) <= limit, f"{context}: {field} must have 1 to {limit} characters")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def lock_board(cursor, workspace_id, source):
    # Project locks alone don't prevent loading one board into two empty projects.
    cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [f"{workspace_id}:{source}"])
    require(cursor.fetchone()[0], "This board is already being imported in this workspace")


def stamp(obj, row):
    # auto_now(_add) otherwise records migration day, not the historical event.
    dates = {k: row[k] for k in ("created_at", "updated_at") if row.get(k)}
    if dates:
        type(obj).objects.filter(pk=obj.pk).update(**dates)
        if isinstance(obj, IssueComment):
            type(obj.description).objects.filter(pk=obj.description_id).update(**dates)


def make(model, project, creator, **fields):
    obj = model(project=project, workspace=project.workspace, created_by=creator, **fields)
    obj.save(disable_auto_set_user=True, force_insert=True)
    return obj


def attachment_attrs(asset):
    name = sanitize_filename(asset["name"])
    size = asset["file_size"]
    require(name, f"Invalid filename for {asset['id']}")
    mime = FILE_TYPES.get(Path(name).suffix.lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    require(
        0 < size <= settings.ATTACHMENT_SIZE_LIMIT,
        f"Asset {asset['id']} outside Plane ATTACHMENT_SIZE_LIMIT "
        f"({size} bytes; limit {settings.ATTACHMENT_SIZE_LIMIT})",
    )
    require(mime in settings.WORK_ITEM_ATTACHMENT_MIME_TYPES, f"Asset {asset['id']}: Plane does not allow {mime}")
    return {"name": name, "size": size, "type": mime}


class Destination:
    def __init__(self, plan, workspace, project_id, operator, *, writing=False, verifying=False, proposed=None):
        self.plan = plan
        self.source = plan["source"]
        self.storage = None
        self.staged = []
        self.reference_assets = {}
        projects = Project.objects.filter(
            pk=project_id, workspace__slug=workspace, workspace__deleted_at=None, archived_at=None
        ).select_related("workspace")
        if writing:
            lock_project_modes(project_id)
            projects = projects.select_for_update(of=("self",))
        self.project = project = projects.first()
        require(project, "Target project not found or archived")
        if expected := plan["report"].get("required_project_name"):
            require(
                project.name == expected,
                f"Monday board {plan['report']['board_id']} requires Plane project '{expected}'",
            )
        if writing:
            with connection.cursor() as cursor:
                lock_board(cursor, project.workspace_id, self.source)
        if "access" in plan or plan["board_kind"] != "public":
            require(
                project.network == ProjectNetwork.SECRET.value,
                "Use a private project for permission-mapped or private/shareable boards",
            )
        require(
            not ProjectExecutionPolicy.objects.filter(project=project, enabled=True).exists(),
            "Disable agent execution for the pilot project",
        )
        if not verifying:
            require(not Issue.objects.filter(project=project).exists(), "Project is not empty. Use verify, not apply.")
            require(
                not Issue.all_objects.filter(workspace=project.workspace, external_source=self.source).exists(),
                "This board was already imported in this workspace",
            )
        workspace_members = WorkspaceMember.objects.filter(workspace=project.workspace, is_active=True).values(
            "member_id"
        )
        members = ProjectMember.objects.filter(
            project=project,
            is_active=True,
            member_id__in=workspace_members,
            member__is_active=True,
            member__is_bot=False,
        ).select_related("member")
        self.users = {}
        self.operator = None
        roles = {}
        for member in members:
            roles[str(member.member_id)] = member.role
            if member.role < ROLE.MEMBER.value:
                continue
            email = normal(member.member.email)
            require(email not in self.users, f"Ambiguous project member: {email}")
            self.users[email] = member.member
            if email == normal(operator) and member.role == ROLE.ADMIN.value:
                self.operator = member.member
        require(self.operator, "Operator must be a human project admin and active workspace member")
        self.roles = roles
        if "access" in plan and proposed is None:
            expected = {normal(p["email"]): ROLE[p["role"].upper()].value for p in plan["access"]["members"].values()}
            expected[normal(operator)] = ROLE.ADMIN.value
            actual = {email: roles[str(user.pk)] for email, user in self.users.items()}
            require(
                actual == expected and len(actual) == len(roles),
                f"Board {plan['report']['board_id']}: project audience or roles differ from the Monday mapping",
            )
        proposed = proposed or ()
        self.states = {state.name: state for state in State.objects.filter(project=project)}
        self.default = next((s for s in self.states.values() if s.default), None)
        self.issue_type = IssueType.objects.filter(
            workspace=project.workspace, project_issue_types__project=project, is_default=True, is_active=True
        ).first()
        self.attrs = {}
        modules = {name for name in plan["modules"].values() if name}
        require(not modules or project.module_view, "Enable Modules on this project or set module mappings to null")
        for name in modules:
            check_length(Module, "name", name, "Module")
        names = [tag["name"] for tag in plan["labels"].values()]
        for name in names:
            check_length(Label, "name", name, "Label")
        require(len(names) == len(set(names)), "Duplicate tag names; adjust the mapping")
        if not verifying:
            require(not Module.objects.filter(project=project, name__in=modules).exists(), "Module name collision")
            require(not Label.objects.filter(project=project, name__in=names).exists(), "Label name collision")
        problems = set()
        for row in plan["rows"]:
            try:
                check_length(Issue, "name", row["name"], f"Item {row['id']}")
                self.state(row)
            except ImportProblem as exc:
                problems.add(str(exc))
            people = [row["author"], *row["assignees"], *(c["author"] for c in row["comments"])]
            for email in people:
                if email is not None and normal(email) not in self.users and normal(email) not in proposed:
                    problems.add(f"Not an active project member: {email}. Map the user or explicitly use null")
            for key in row["files"]:
                try:
                    attrs = attachment_attrs(plan["files"][key])
                    example_path = f"{project.workspace_id}/{uuid.UUID(int=0).hex}-{attrs['name']}"
                    check_length(FileAsset, "asset", example_path, f"Asset {key}")
                    self.attrs[key] = attrs
                except ImportProblem as exc:
                    problems.add(str(exc))
        require(not problems, "\n".join(sorted(problems)))
        self.identity = {
            "workspace": workspace,
            "workspace_id": str(project.workspace_id),
            "project": str(project.pk),
            "name": project.name,
            "visibility": ProjectNetwork(project.network).name.lower(),
            "identifier": project.identifier,
            "operator": str(self.operator.pk),
            "subscriptions": "mapped_creator_and_assignees",
        }
        self.digest = fingerprint(
            {
                "target": self.identity,
                "plan": plan,
                "attrs": self.attrs,
                "users": {key: user.pk for key, user in self.users.items()},
                "roles": roles,
                "states": {name: [state.pk, state.group, state.default] for name, state in self.states.items()},
                "type": self.issue_type.pk if self.issue_type else None,
            }
        )

    def user(self, email):
        if email is None:
            return self.operator
        return self.users[normal(email)]

    def subscriber_ids(self, row):
        # A missing author uses the operator for attribution only.
        return {self.user(email).pk for email in (row["author"], *row["assignees"]) if email is not None}

    def state(self, row):
        state = self.states.get(row["state"]) if "state" in row else self.default
        require(state, f"Missing Plane state {row.get('state', '(default)')}; available: {', '.join(self.states)}")
        if group := self.plan["report"]["required_state_groups"].get(state.name):
            require(state.group == group, f"Plane state '{state.name}' must be in the {group} group")
        return state

    def check_bytes(self, path, key, *, expected=None):
        if not self.storage:
            self.storage = S3Storage()
        response = self.storage.s3_client.get_object(Bucket=self.storage.aws_storage_bucket_name, Key=path)
        with closing(response["Body"]) as stream:
            actual = digest(stream)
        require(
            actual == (expected or self.plan["files"][key]["sha256"]), f"Stored attachment {key} has different contents"
        )

    def resolve_references(self, *, writing=False, check_bytes=True):
        account = self.source.rsplit(":", 1)[0]
        for key, ref in sorted(self.plan.get("references", {}).items()):
            origin = f"{account}:{ref['board_id']}"
            candidates = (
                AttachmentReference.eligible_assets(self.project.workspace_id)
                .filter(
                    issue__external_source=origin,
                    issue__external_id=ref["item_id"],
                    external_source=origin,
                    external_id=key,
                )
                .exclude(project=self.project)
            )
            if writing:
                candidates = candidates.select_for_update(of=("self",))
            found = list(candidates)
            require(
                len(found) == 1 and found[0].size == ref["size"],
                f"Missing or ambiguous source for attachment {key}. Verify board {ref['board_id']} first",
            )
            asset = found[0]
            if check_bytes:
                self.check_bytes(asset.asset.name, key, expected=ref["sha256"])
            self.reference_assets[key] = asset
        if self.reference_assets:
            self.digest = fingerprint([self.digest, {key: a.pk for key, a in self.reference_assets.items()}])

    def reference_urls(self, *, create=False):
        result = {}
        for key, asset in self.reference_assets.items():
            if create:
                reference, _ = AttachmentReference.objects.get_or_create(asset=asset)
            else:
                reference = AttachmentReference.objects.filter(asset=asset).first()
                require(reference, f"Missing attachment reference {key}")
            result[key] = reference.path(self.project.workspace.slug)
        return result

    def attach(self, issue, key, folder):
        if not self.storage:
            self.storage = S3Storage()
        attrs = self.attrs[key]
        path = f"{self.project.workspace_id}/{uuid.uuid4().hex}-{attrs['name']}"
        self.staged.append(path)
        with (folder / "files" / key).open("rb") as file:
            require(self.storage.upload_file(file, path, attrs["type"], extra_args={}), f"Upload failed: {key}")
        self.check_bytes(path, key)
        asset = make(
            FileAsset,
            self.project,
            self.operator,
            issue=issue,
            asset=path,
            attributes=attrs,
            size=attrs["size"],
            entity_type=FileAsset.EntityTypeContext.ISSUE_ATTACHMENT,
            is_uploaded=True,
            external_source=self.source,
            external_id=key,
        )
        stamp(asset, self.plan["files"][key])
        return asset.asset_url

    def rollback_files(self):
        for path in self.staged:
            try:
                self.storage.s3_client.delete_object(Bucket=self.storage.aws_storage_bucket_name, Key=path)
            except (ClientError, BotoCoreError, OSError):
                print(f"Remove staged object manually: {path}", file=sys.stderr)

    def write(self, folder):
        project = self.project
        references = self.reference_urls(create=True)
        modules = {
            key: make(Module, project, self.operator, name=name, external_source=self.source, external_id=key)
            for key, name in reversed(self.plan["modules"].items())
            if name
        }
        labels = {
            key: make(
                Label,
                project,
                self.operator,
                name=tag["name"],
                color=tag["color"],
                external_source=self.source,
                external_id=key,
            )
            for key, tag in self.plan["labels"].items()
        }
        issues = {}
        subscriptions = []
        for row in self.plan["rows"]:
            creator = self.user(row["author"])
            state = self.state(row)
            issue = make(
                Issue,
                project,
                creator,
                name=row["name"],
                description_html=row["html"],
                state=state,
                type=self.issue_type,
                priority=row.get("priority", "none"),
                parent=issues.get(row["parent"]),
                start_date=row.get("start_date"),
                target_date=row.get("target_date"),
                external_source=self.source,
                external_id=row["id"],
                execution_mode="inherit",
            )
            issues[row["id"]] = issue
            stamp(issue, row)
            if state.group == "completed":
                # Never report the migration time as the completion time.
                Issue.objects.filter(pk=issue.pk).update(completed_at=row.get("completed_at"))
            make(IssueLink, project, self.operator, issue=issue, title="Original Monday item", url=row["url"])
            if row["group"] in modules:
                make(ModuleIssue, project, self.operator, issue=issue, module=modules[row["group"]])
            for email in row["assignees"]:
                make(IssueAssignee, project, self.operator, issue=issue, assignee=self.user(email))
            subscriptions.extend(
                IssueSubscriber(
                    workspace_id=project.workspace_id,
                    project=project,
                    issue=issue,
                    subscriber_id=user_id,
                    created_by=self.operator,
                    updated_by=self.operator,
                )
                for user_id in self.subscriber_ids(row)
            )
            for key in row["labels"]:
                make(IssueLabel, project, self.operator, issue=issue, label=labels[key])
            urls = {key: self.attach(issue, key, folder) for key in row["files"]}
            urls.update({key: references[key] for key in row.get("file_references", [])})
            # Only replace href attributes after the file records exist. Keep the
            # stripped text, imported timestamps and manual contract untouched.
            if "<a data-monday-asset=" in row["html"]:
                Issue.objects.filter(pk=issue.pk).update(description_html=linked_html(row["html"], urls, urls))
            comments = {}
            for post in row["comments"]:
                writer = self.user(post["author"])
                comment = make(
                    IssueComment,
                    project,
                    writer,
                    issue=issue,
                    actor=writer,
                    comment_html=linked_comment(post, urls),
                    parent=comments.get(post["parent"]),
                    external_source=self.source,
                    external_id=post["id"],
                )
                stamp(comment, post)
                comments[post["id"]] = comment
        IssueSubscriber.objects.bulk_create(subscriptions)
        for key, other, kind in self.plan["relations"]:
            make(
                IssueRelation,
                project,
                self.operator,
                issue=issues[key],
                related_issue=issues[other],
                relation_type=kind,
            )

    def verify(self, *, check_bytes=True):
        rows = self.plan["rows"]
        project = self.project

        def records(model):
            return model.objects.filter(project=project, external_source=self.source)

        def indexed(query, expected, kind):
            entries = {obj.external_id: obj for obj in query}
            require(len(query) == len(entries) and entries.keys() == expected, f"{kind} IDs or count mismatch")
            return entries

        def dates(obj, row):
            return all(
                not row.get(k) or getattr(obj, k) == datetime.fromisoformat(row[k])
                for k in ("created_at", "updated_at")
            )

        def pairs(model, field):
            result = defaultdict(set)
            for key, value in model.objects.filter(project=project, issue__external_source=self.source).values_list(
                "issue_id", field
            ):
                result[key].add(value)
            return result

        # External IDs are only unique within a source. Compare links using the imported Plane IDs.
        names = {key: name for key, name in self.plan["modules"].items() if name}
        modules = indexed(records(Module), names.keys(), "Module")
        require(all(modules[key].name == name for key, name in names.items()), "Module mismatch")
        labels = indexed(records(Label), self.plan["labels"].keys(), "Label")
        require(
            all(
                labels[key].name == tag["name"] and labels[key].color == tag["color"]
                for key, tag in self.plan["labels"].items()
            ),
            "Label mismatch",
        )
        issues = indexed(
            records(Issue).select_related("coordination_contract"), {row["id"] for row in rows}, "Work item"
        )
        assignments = pairs(IssueAssignee, "assignee_id")
        subscriptions = pairs(IssueSubscriber, "subscriber_id")
        tags = pairs(IssueLabel, "label_id")
        groups = pairs(ModuleIssue, "module_id")
        links = pairs(IssueLink, "url")
        attachments = defaultdict(dict)
        files = {(row["id"], key) for row in rows for key in row["files"]}
        for asset in records(FileAsset).select_related("issue", "workspace"):
            require(asset.issue_id, "Attachment missing work item")
            pair = (asset.issue.external_id, asset.external_id)
            require(
                pair in files
                and asset.issue_id == issues[pair[0]].pk
                and asset.entity_type == FileAsset.EntityTypeContext.ISSUE_ATTACHMENT
                and asset.size == self.attrs[asset.external_id]["size"]
                and asset.is_uploaded
                and not asset.is_deleted
                and asset.attributes == self.attrs[asset.external_id]
                and dates(asset, self.plan["files"][asset.external_id]),
                "Attachment mismatch",
            )
            files.remove(pair)
            attachments[asset.issue.external_id][asset.external_id] = asset.asset_url
            if check_bytes:
                self.check_bytes(asset.asset.name, asset.external_id)
        require(not files, "Missing attachments")
        if self.plan.get("references") and not self.reference_assets:
            self.resolve_references(check_bytes=check_bytes)
        references = self.reference_urls()
        comments = indexed(
            records(IssueComment).select_related("description"),
            {post["id"] for row in rows for post in row["comments"]},
            "Comment",
        )
        for row in rows:
            key = row["id"]
            attachments[key].update({k: references[k] for k in row.get("file_references", [])})
            issue = issues[key]
            state = self.state(row)
            completion = row.get("completed_at") if state.group == "completed" else None
            require(
                not issue.is_draft
                and issue.archived_at is None
                and issue.name == row["name"]
                and issue.state_id == state.pk
                and issue.completed_at == (datetime.fromisoformat(completion) if completion else None)
                and issue.description_html == linked_html(row["html"], attachments[key], attachments[key])
                and issue.created_by_id == self.user(row["author"]).pk
                and issue.priority == row.get("priority", "none")
                and dates(issue, row)
                and issue.parent_id == (issues[row["parent"]].pk if row["parent"] else None)
                and (issue.start_date.isoformat() if issue.start_date else None) == row.get("start_date")
                and (issue.target_date.isoformat() if issue.target_date else None) == row.get("target_date"),
                f"Work item mismatch: {key}",
            )
            contract = getattr(issue, "coordination_contract", None)
            require(
                issue.execution_mode == "inherit"
                and contract
                and contract.status == "manual"
                and contract.owner_id == issue.created_by_id,
                f"Unexpected agent mode or owner on {key}",
            )
            require(
                assignments[issue.pk] == {self.user(email).pk for email in row["assignees"]}
                and tags[issue.pk] == {labels[tag].pk for tag in row["labels"]}
                and links[issue.pk] == {row["url"]}
                and groups[issue.pk] == ({modules[row["group"]].pk} if row["group"] in modules else set()),
                f"Metadata mismatch: {key}",
            )
            require(subscriptions[issue.pk] == self.subscriber_ids(row), f"Subscription mismatch: {key}")
            for post in row["comments"]:
                comment = comments[post["id"]]
                require(
                    comment.issue_id == issue.pk
                    and comment.comment_html == linked_comment(post, attachments[key])
                    and comment.description_id
                    and comment.description.description_html == comment.comment_html
                    and comment.created_by_id == comment.actor_id == self.user(post["author"]).pk
                    and dates(comment, post)
                    and comment.parent_id == (comments[post["parent"]].pk if post["parent"] else None),
                    f"Comment mismatch: {post['id']}",
                )
        # Cross-project edges are checked as a complete set in verify-links.
        actual = IssueRelation.objects.filter(
            project=project, issue__external_source=self.source, related_issue__project=project
        ).values_list("issue_id", "related_issue_id", "relation_type")
        expected = [(issues[a].pk, issues[b].pk, kind) for a, b, kind in self.plan["relations"]]
        require(sorted(actual) == sorted(expected), "Relationship mismatch")
        require(
            not CoordinationEvent.objects.filter(project=project, issue__external_source=self.source).exists(),
            "Unexpected coordination events",
        )
        return issues


def check_move_destinations(target, writing):
    moves = target.plan["report"].get("feature_backlog_moves")
    if not moves or not moves["matches"]:
        return
    expected = {key for keys in moves["matches"].values() for key in keys}
    account = target.source.rsplit(":", 1)[0]
    issues = Issue.objects.filter(
        workspace_id=target.project.workspace_id,
        project__archived_at__isnull=True,
        project__deleted_at__isnull=True,
        external_source=f"{account}:{moves['board_id']}",
        external_id__in=expected,
        archived_at__isnull=True,
        is_draft=False,
    ).exclude(project=target.project)
    if writing:
        issues = issues.select_for_update(of=("self",))
    found = list(issues.values_list("external_id", "project_id"))
    require(
        len(found) == len(expected) and {key for key, _ in found} == expected and len({pk for _, pk in found}) == 1,
        "Import and verify the Feature backlog project first; a move destination is missing or ambiguous",
    )


def run(args, plan):
    require(not plan["report"]["blockers"], "Fix the blockers reported by plan before targeting Plane")
    require(not settings.DATABASE_ROUTERS, "Disable read replicas for the one-shot process (ENABLE_READ_REPLICA=0)")
    accounts = args.command in ("check-accounts", "activate-accounts")
    writing = args.command in ("apply", "activate-accounts")
    verifying = args.command == "verify" or accounts
    with transaction.atomic(durable=True):
        if not writing:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
        target = Destination(plan, args.workspace, args.project, args.operator, writing=writing, verifying=verifying)
        check_move_destinations(target, writing)
        target.resolve_references(writing=writing)
        if accounts:
            from accounts import convert

            target.verify(check_bytes=False)
            return convert(args, target)
        result = {"target": target.identity, "report": plan["report"]}
        if writing:
            require(target.digest == args.confirm, "Plan or target changed. Run check again and review its digest")
            try:
                target.write(args.folder)
                target.verify(check_bytes=False)
            except BaseException:
                # The transaction has not reached COMMIT. Never remove blobs after an uncertain commit.
                target.rollback_files()
                raise
            result["status"] = "imported"
        elif verifying:
            target.verify()
            result["status"] = "verified"
        else:
            result.update(status="ready", confirm=target.digest)
    return result
