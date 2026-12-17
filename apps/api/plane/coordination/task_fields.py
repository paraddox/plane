# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from uuid import uuid4

from crum import get_current_request
from django.db import transaction
from rest_framework import serializers

from plane.db.models import APIToken, Issue, ProjectMember, ProjectRelease, User, WorkItemContract, WorkspaceMember
from plane.db.models.coordination import TASK_MODE_CHOICES
from .contracts import (
    CoordinationConflict,
    CriterionSerializer,
    edit_contract,
    emit_ready,
    ensure_task_contract,
    require_editor,
    require_human,
    switch_execution,
)
from .modes import initial_status, lock_project_modes


class TaskIntentSerializer(serializers.Serializer):
    execution_mode = serializers.ChoiceField(choices=TASK_MODE_CHOICES, required=False)
    requirements = serializers.CharField(required=False, allow_blank=True)
    definition_of_done = CriterionSerializer(many=True, required=False)
    release_id = serializers.PrimaryKeyRelatedField(
        queryset=ProjectRelease.objects.all(), required=False, allow_null=True
    )

    def validate_definition_of_done(self, criteria):
        result = [{"id": str(item.get("id") or uuid4()), "description": item["description"]} for item in criteria]
        if len({item["id"] for item in result}) != len(result):
            raise serializers.ValidationError("Criterion IDs must be unique.")
        return result

    def validate_release_id(self, release):
        project_id = self.context.get("project_id", self.instance.project_id if self.instance else None)
        if release and str(release.project_id) != str(project_id):
            raise serializers.ValidationError("Release must belong to this project.")
        return release

    def validate_human_assignees(self, values):
        identifiers = {getattr(value, "pk", value) for value in values}
        project = self.context.get("project_id", self.instance.project_id if self.instance else None)
        members = ProjectMember.objects.filter(project_id=project, is_active=True, role__gte=15).values("member_id")
        workspace_members = WorkspaceMember.objects.filter(
            workspace__workspace_project__pk=project, is_active=True
        ).values("member_id")
        humans = User.objects.filter(pk__in=identifiers, is_bot=False, is_active=True)
        if humans.filter(pk__in=members).filter(pk__in=workspace_members).count() != len(identifiers):
            raise serializers.ValidationError("Assignees must be active human members of this project.")
        return values

    def validate_assignee_ids(self, values):
        return self.validate_human_assignees(values)

    def validate_assignees(self, values):
        return self.validate_human_assignees(values)


class TaskFieldsSerializer(TaskIntentSerializer):
    effective_execution_mode = serializers.CharField(read_only=True)
    spec_revision = serializers.IntegerField(read_only=True)
    expected_revision = serializers.IntegerField(required=False, write_only=True, min_value=1)

    def task_values(self, values):
        intent = {name: values.pop(name) for name in ("requirements", "definition_of_done") if name in values}
        if "release_id" in values:
            intent["release"] = values.pop("release_id")
        return intent

    @transaction.atomic
    def save(self, **kwargs):
        original = self.validated_data
        values = dict(original)
        intent = self.task_values(values)
        expected = values.pop("expected_revision", None)
        creating = self.instance is None
        contract = None
        description_changed = False
        mode_changed = False
        was_closed = False
        request = self.context.get("request") or get_current_request()
        if creating and values.get("execution_mode") == "agent":
            require_human(request)
        if not creating:
            # Personal-key writes already hold issue locks. They may echo, but not change, the mode.
            if "execution_mode" in values and not isinstance(getattr(request, "auth", None), APIToken):
                lock_project_modes(self.instance.project_id)
            self.instance = Issue.objects.select_for_update().get(pk=self.instance.pk)
            contract = WorkItemContract.objects.select_for_update().filter(issue=self.instance).first()
            mode_changed = "execution_mode" in values and values["execution_mode"] != self.instance.execution_mode
            was_closed = self.instance.archived_at or (
                self.instance.state_id and self.instance.state.group in ("completed", "cancelled")
            )
            description_changed = (
                "description_html" in values and values["description_html"] != self.instance.description_html
            )
            if mode_changed or intent or description_changed or "assignee_ids" in values or "assignees" in values:
                if hasattr(self.instance, "agent_child"):
                    raise CoordinationConflict(
                        "This subtask's scope and ownership are managed by its parent execution."
                    )
                if contract and contract.status in ("merging", "merged"):
                    raise CoordinationConflict("A merging or completed task cannot change product intent or ownership.")
                if request is None:
                    raise serializers.ValidationError("Task intent changes require an authenticated request.")
                if mode_changed or not contract or contract.status != "manual":
                    require_editor(request, self.instance.project, contract=contract, issue=self.instance)
            # Apply an opt-out before the database checks the new completion state.
            # The issue and its contract are both locked until the entire edit commits.
            if mode_changed or intent or description_changed:
                if mode_changed:
                    self.instance.execution_mode = values["execution_mode"]
                if "release" in intent:
                    intent["release"] = str(intent["release"].pk) if intent["release"] else None
                intent["expected_revision"] = (
                    expected if intent or mode_changed else (contract.spec_revision if contract else None)
                )
                contract, _ = edit_contract(
                    request,
                    self.instance,
                    contract,
                    intent,
                    material_change=description_changed,
                    mode_changed=mode_changed,
                )
        # Keep task intent out of the model constructor; the versioned specification is its single store.
        self._validated_data = values
        try:
            issue = super().save(**kwargs)
        finally:
            self._validated_data = original
        state = issue.state if "state" in values else None
        if creating:
            contract = ensure_task_contract(issue)
            if contract and intent:
                for name, value in intent.items():
                    setattr(contract, name, value)
                contract.save()
        if (
            was_closed
            and contract
            and contract.status != "merged"
            and not issue.archived_at
            and issue.state_id
            and issue.state.group in ("backlog", "unstarted", "started")
        ):
            contract.issue = issue
            switch_execution(request, contract, initial_status(issue))
        if (
            contract
            and not issue.is_draft
            and (
                contract.status == "draft"
                or (
                    contract.status == "cancelled"
                    and state is not None
                    and state.group in ("backlog", "unstarted", "started")
                )
            )
        ):
            contract.status = "ready"
            contract.save(update_fields=["status", "updated_at"])
            emit_ready(contract, request.user, issue)
        issue._state.fields_cache.pop("coordination_contract", None)
        if contract and contract.status != "manual" and state is not None and state.group == "cancelled":
            from .execution import cancel_execution
            from .contracts import clear_advance_authorization
            from plane.db.models import AgentRun

            runs = list(AgentRun.objects.filter(contract=contract, status__in=["active", "merging"]))
            for run in runs:
                cancel_execution(request, issue.project, run.pk)
            if not runs:
                contract.status = "cancelled"
                clear_advance_authorization(contract)
                contract.save()
        relation_fields = [name for name in ("assignees", "assignee_ids", "labels", "label_ids") if name in values]
        if not creating and relation_fields:
            from .changes import emit_task_change

            emit_task_change(issue.pk, "task.updated", actor=request.user, payload={"changed_fields": relation_fields})
        return issue
