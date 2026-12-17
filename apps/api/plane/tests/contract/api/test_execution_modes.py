import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from plane.api.serializers.intake import IntakeIssueUpdateSerializer
from plane.app.serializers.intake import IntakeIssueSerializer
from plane.db.models import (
    AgentRun,
    APIToken,
    CoordinationEvent,
    Intake,
    IntakeIssue,
    Issue,
    Project,
    ProjectMember,
    ProjectRelease,
    RunTarget,
    State,
    User,
    WorkItemContract,
    WorkspaceMember,
)
from .test_coordination_contracts import coordination as coordination
from .test_coordination_execution import (
    claim,
    execution as execution,
    execution_child as execution_child,
    worker_client,
)
from .test_coordination_handoff import handoff, refresh


pytestmark = pytest.mark.django_db


def tasks(project):
    return f"/api/workspaces/{project.workspace.slug}/projects/{project.pk}/issues/"


def create(client, project, **values):
    result = client.post(tasks(project), {"name": "Task", **values}, format="json")
    assert result.status_code == 201, result.data
    return Issue.objects.get(pk=result.data["id"])


def change(client, issue, mode, revision=None):
    return client.patch(
        tasks(issue.project) + f"{issue.pk}/",
        {"execution_mode": mode, "expected_revision": revision or issue.spec_revision},
        format="json",
    )


def policy(execution, default, enabled=True):
    _, human, *_, prefix = execution
    result = human.put(
        prefix.replace("/api/v1/", "/api/") + "policy/",
        {"enabled": enabled, "default_mode": default},
        format="json",
    )
    assert result.status_code == 200, result.data
    assert result.data["default_mode"] == default


@pytest.fixture
def manual(workspace, create_user):
    project = Project.objects.create(workspace=workspace, name="Manual", identifier="MAN")
    ProjectMember.objects.create(project=project, member=create_user, role=20)
    todo = State.objects.create(project=project, name="Todo", group="unstarted", default=True, color="#ffffff")
    done = State.objects.create(project=project, name="Done", group="completed", color="#000000")
    client = APIClient()
    client.force_login(create_user)
    return client, project, todo, done


def test_new_project_can_finish_reopen_and_create_completed_tasks_without_agents(manual):
    client, project, todo, done = manual
    url = tasks(project).replace("/issues/", "/coordination/policy/")
    data = client.get(url).json()
    assert data["default_mode"] == "manual" and not data["enabled"]
    release = ProjectRelease.objects.create(project=project, name="Launch", identifier="R1")
    issue = create(
        client,
        project,
        requirements="Write release notes",
        release_id=str(release.pk),
        definition_of_done=[{"description": "Notes published"}],
    )
    assert issue.execution_mode == "inherit" and issue.effective_execution_mode == "manual"
    detail = tasks(project) + f"{issue.pk}/"
    for state in (done, todo, done):
        response = client.patch(detail, {"state_id": str(state.pk)}, format="json")
        assert response.status_code == 200, response.data
        issue.refresh_from_db()
        assert issue.state_id == state.pk and bool(issue.completed_at) == (state == done)
        assert issue.release_id == release.pk and issue.requirements == "Write release notes"
        assert issue.definition_of_done[0]["description"] == "Notes published"
    assert create(client, project, state_id=str(done.pk)).completed_at
    assert not CoordinationEvent.objects.filter(project=project, kind="task.ready").exists()


def test_unconfigured_project_rejects_agent_opt_in_without_partial_changes(manual):
    client, project, _, _ = manual
    url = tasks(project).replace("/issues/", "/coordination/policy/")
    issue = create(client, project)
    assert change(client, issue, "agent").status_code == 400
    assert client.put(url, {"enabled": True, "default_mode": "agent"}, format="json").status_code == 400
    assert (
        client.post(tasks(project), {"name": "No worker", "execution_mode": "agent"}, format="json").status_code == 400
    )
    assert Issue.objects.filter(project=project).count() == 1
    issue.refresh_from_db()
    assert issue.execution_mode == "inherit" and issue.spec_revision == 1
    assert not CoordinationEvent.objects.filter(project=project, kind="task.ready").exists()


@pytest.mark.parametrize("choice", ["inherit", "agent"])
def test_removing_manual_override_requires_current_agent_setup(execution, choice):
    _, human, project, _, _, _, _, _, dispatcher_key, _ = execution
    issue = create(human, project, execution_mode="manual")
    dispatcher_key.is_active = False
    dispatcher_key.save(update_fields=["is_active"])

    response = change(human, issue, choice)
    assert response.status_code == 400, response.data
    assert "execution_mode" in response.data
    issue.refresh_from_db()
    assert issue.execution_mode == "manual" and issue.spec_revision == 1
    assert not CoordinationEvent.objects.filter(issue=issue, kind="task.ready").exists()


def test_project_default_moves_only_inherited_open_items_and_dispatches_once(execution):
    dispatcher, human, project, _, _, _, _, worker, _, prefix = execution
    policy(execution, "manual")
    inherited = create(human, project)
    pinned = create(human, project, execution_mode="manual")
    agent = create(human, project, execution_mode="agent")
    done = State.objects.create(project=project, name="Done", group="completed", color="#ffffff")
    closed = create(human, project, state_id=str(done.pk))

    def candidates():
        return {str(row["issue"]) for row in dispatcher.get(prefix + "candidates/").data["results"]}

    assert candidates() == {str(agent.pk)}
    for _ in range(2):
        policy(execution, "agent")
    assert candidates() == {str(agent.pk), str(inherited.pk), str(execution[3].pk)}
    assert CoordinationEvent.objects.filter(issue=inherited, kind="task.ready").count() == 1
    assert not CoordinationEvent.objects.filter(issue__in=[closed, pinned], kind="task.ready").exists()
    assert change(human, inherited, "manual", revision=1).status_code == 409
    assert human.patch(tasks(project) + f"{pinned.pk}/", {"state": str(done.pk)}, format="json").status_code == 200
    assert human.patch(tasks(project) + f"{agent.pk}/", {"state": str(done.pk)}, format="json").status_code == 400
    denied = dispatcher.post(
        prefix + f"work-items/{pinned.pk}/claim/",
        {"agent": str(worker.pk), "worker_id": "test", "repository": "example/test", "base_branch": "main"},
        format="json",
    )
    assert denied.status_code == 409
    todo = State.objects.get(project=project, group="unstarted")
    assert human.patch(tasks(project) + f"{closed.pk}/", {"state": str(todo.pk)}, format="json").status_code == 200
    assert str(closed.pk) in candidates()
    policy(execution, "manual")
    assert candidates() == {str(agent.pk)}
    assert change(human, agent, "inherit").status_code == 200
    assert candidates() == set()


def test_opt_out_cancels_worker_and_never_resurrects_keys(execution):
    _, human, project, issue, _, _, _, _, _, prefix = execution
    assignment, run_id, grant = handoff(execution)
    key = refresh(execution, assignment, run_id)
    assert key.status_code == 201
    assert change(human, issue, "manual").status_code == 200
    assert AgentRun.objects.get(pk=run_id).status == "cancelled"
    assert not APIToken.objects.filter(pk__in=[grant.data["id"], key.data["id"]], is_active=True).exists()
    issue.refresh_from_db()
    assert issue.effective_execution_mode == "manual"
    assert change(human, issue, "inherit").status_code == 200
    assert WorkItemContract.objects.get(issue=issue).status == "ready"
    assert assignment.get(prefix + f"runs/{run_id}/").status_code == 403


def test_manual_personal_key_can_sync_but_not_delegate(manual, api_key_client):
    _, project, _, done = manual
    url = f"/api/v1/workspaces/{project.workspace.slug}/projects/{project.pk}/work-items/upsert/"
    data = {"external_id": "example", "external_source": "sync", "name": "Imported"}
    created = api_key_client.put(url, data, format="json")
    assert created.status_code == 201, created.data
    updated = api_key_client.put(
        url, {**data, "state": str(done.pk), "description_html": "<p>Synced</p>"}, format="json"
    )
    assert updated.status_code == 200, updated.data
    assert Issue.objects.get(pk=created.data["id"]).completed_at
    denied = api_key_client.put(url, {**data, "execution_mode": "agent"}, format="json")
    assert denied.status_code == 403


def test_draft_published_with_explicit_manual_override_in_agent_project(execution):
    _, human, project, *_ = execution
    workspace = f"/api/workspaces/{project.workspace.slug}/"
    response = human.post(
        workspace + "draft-issues/",
        {"project_id": str(project.pk), "name": "Manual draft", "execution_mode": "manual"},
        format="json",
    )
    assert response.status_code == 201, response.data
    draft = response.data["id"]
    assert human.get(workspace + f"draft-issues/{draft}/").data["execution_mode"] == "manual"
    published = human.post(workspace + f"draft-to-issue/{draft}/", {"name": "Manual draft"}, format="json")
    assert published.status_code == 201, published.data
    item = Issue.objects.get(pk=published.data["id"])
    assert item.execution_mode == item.effective_execution_mode == "manual"
    assert not CoordinationEvent.objects.filter(issue=item, kind="task.ready").exists()


def test_manual_member_can_edit_but_only_owners_and_admins_can_delegate(execution):
    _, human, project, issue, _, _, _, _, _, prefix = execution
    policy(execution, "manual")
    issue.refresh_from_db()
    member = User.objects.create(email="member@manual.test", username="manual-member")
    WorkspaceMember.objects.create(workspace=project.workspace, member=member, role=15)
    ProjectMember.objects.create(project=project, member=member, role=15)
    client = APIClient()
    client.force_login(member)
    detail = tasks(project) + f"{issue.pk}/"
    edited = client.patch(detail, {"requirements": "Updated", "expected_revision": issue.spec_revision}, format="json")
    assert edited.status_code == 200, edited.data
    issue.refresh_from_db()
    assert change(client, issue, "agent").status_code == 403
    assert human.patch(detail, {"assignee_ids": [str(member.pk)]}, format="json").status_code == 200
    response = change(client, issue, "agent")
    assert response.status_code == 200, response.data
    assert response.data["execution_mode"] == response.data["effective_execution_mode"] == "agent"
    issue.refresh_from_db()
    assert issue.requirements == "Updated"
    agent, _ = worker_client(execution, claim(execution))
    assert (
        agent.patch(
            prefix.replace("coordination/", "work-items/") + f"{issue.pk}/",
            {"execution_mode": "manual", "expected_revision": issue.spec_revision},
            format="json",
        ).status_code
        == 403
    )


def test_pinning_current_mode_keeps_run_and_reset_to_manual_project_stops_it(execution):
    _, human, project, issue, *_ = execution
    run_id = claim(execution)
    assert change(human, issue, "agent").status_code == 200
    policy(execution, "manual")
    issue.refresh_from_db()
    assert issue.execution_mode == "agent"
    assert AgentRun.objects.get(pk=run_id).status == "active"
    assert change(human, issue, "inherit").status_code == 200
    assert AgentRun.objects.get(pk=run_id).status == "cancelled"
    assert human.get(tasks(project) + f"{issue.pk}/").data["effective_execution_mode"] == "manual"


def test_disabled_execution_resets_inherited_agent_default_and_blocks_pinned_dispatch(execution):
    dispatcher, human, project, issue, *_, prefix = execution
    pinned = create(human, project, execution_mode="agent")
    url = prefix.replace("/api/v1/", "/api/") + "policy/"
    disabled = human.put(url, {"enabled": False}, format="json")
    assert disabled.status_code == 200, disabled.data
    assert disabled.data["default_mode"] == "manual"
    issue.refresh_from_db()
    assert issue.effective_execution_mode == "manual"
    assert not dispatcher.get(prefix + "candidates/").data["results"]
    assert change(human, issue, "agent").status_code == 400
    policy(execution, "manual", enabled=True)
    assert [str(row["issue"]) for row in dispatcher.get(prefix + "candidates/").data["results"]] == [str(pinned.pk)]
    assert CoordinationEvent.objects.filter(issue=pinned, kind="task.ready").count() == 2


def test_opt_out_and_finish_in_one_edit_does_not_cancel_worker_on_stale_input(execution):
    _, human, project, issue, *_ = execution
    _, run_id, grant = handoff(execution)
    done = State.objects.create(project=project, name="Done", group="completed", color="#000000")
    url = tasks(project) + f"{issue.pk}/"
    values = {"execution_mode": "manual", "state_id": str(done.pk), "requirements": "Handled offline"}
    stale = human.patch(url, {**values, "expected_revision": issue.spec_revision + 1}, format="json")
    assert stale.status_code == 409, stale.data
    assert AgentRun.objects.get(pk=run_id).status == "active"
    assert APIToken.objects.get(pk=grant.data["id"]).is_active
    result = human.patch(url, {**values, "expected_revision": issue.spec_revision}, format="json")
    assert result.status_code == 200, result.data
    issue.refresh_from_db()
    assert issue.completed_at and issue.effective_execution_mode == "manual"
    assert issue.requirements == "Handled offline" and issue.spec_revision == 2
    assert AgentRun.objects.get(pk=run_id).status == "cancelled"
    assert not APIToken.objects.get(pk=grant.data["id"]).is_active


def pending_intake(project, create_user, mode="inherit"):
    triage = State.objects.create(project=project, name="Triage", group="triage", color="#777777")
    issue = Issue(project=project, name="Request", created_by=create_user, state=triage, execution_mode=mode)
    issue.save(disable_auto_set_user=True)
    intake = Intake.objects.create(project=project, name="Intake")
    return IntakeIssue.objects.create(project=project, issue=issue, intake=intake)


@pytest.mark.parametrize("serializer", [IntakeIssueSerializer, IntakeIssueUpdateSerializer])
@pytest.mark.parametrize("mode,rollout", [("inherit", False), ("inherit", True), ("manual", True)])
def test_intake_dispatches_only_on_acceptance(execution, create_user, serializer, mode, rollout):
    project = execution[2]
    if rollout:
        policy(execution, "manual")
    item = pending_intake(project, create_user, mode)
    issue = item.issue
    if rollout:
        policy(execution, "agent")
    ready = CoordinationEvent.objects.filter(issue=issue, kind="task.ready")
    assert not ready.exists()
    for _ in range(2):
        accepted = serializer(item, data={"status": 1}, partial=True)
        accepted.is_valid(raise_exception=True)
        accepted.save()
    issue.refresh_from_db()
    assert issue.state.default
    if mode == "manual":
        assert not ready.exists()
    else:
        assert ready.get().spec_revision == issue.spec_revision


@pytest.mark.parametrize("serializer", [IntakeIssueSerializer, IntakeIssueUpdateSerializer])
def test_accepting_intake_preserves_a_concurrent_manual_override(execution, create_user, serializer):
    _, human, project, *_ = execution
    item = pending_intake(project, create_user)
    issue = item.issue
    accepted = serializer(item, data={"status": 1}, partial=True)
    accepted.is_valid(raise_exception=True)
    response = human.patch(
        tasks(project).replace("/issues/", "/intake-issues/") + f"{issue.pk}/",
        {"issue": {"execution_mode": "manual", "expected_revision": issue.spec_revision}},
        format="json",
    )
    assert response.status_code == 200, response.data
    accepted.save()
    issue.refresh_from_db()
    assert issue.execution_mode == issue.effective_execution_mode == "manual"
    assert not CoordinationEvent.objects.filter(issue=issue, kind="task.ready").exists()


@pytest.mark.parametrize("combined", [False, True])
def test_reopening_edited_cancelled_task_queues_current_revision_once(execution, combined):
    _, human, project, *_ = execution
    cancelled = State.objects.create(project=project, name="Cancelled", group="cancelled", color="#777777")
    todo = State.objects.get(project=project, default=True)
    issue = create(human, project)
    url = tasks(project) + f"{issue.pk}/"
    assert human.patch(url, {"state_id": str(cancelled.pk)}, format="json").status_code == 200
    new_ready = CoordinationEvent.objects.filter(issue=issue, kind="task.ready", spec_revision__gt=1)
    edit = {"description_html": "<p>Change requested</p>"}
    if not combined:
        assert human.patch(url, edit, format="json").status_code == 200
        assert WorkItemContract.objects.get(issue=issue).status == "cancelled"
        assert not new_ready.exists()
        edit = {}
    response = human.patch(url, {**edit, "state_id": str(todo.pk)}, format="json")
    assert response.status_code == 200, response.data
    issue.refresh_from_db()
    assert issue.coordination_contract.status == "ready"
    assert new_ready.get().spec_revision == issue.spec_revision


def test_worker_decomposition_locks_project_before_task_like_project_mode_changes(execution):
    _, _, _, issue, *_, prefix = execution
    worker, _ = worker_client(execution, claim(execution))
    with CaptureQueriesContext(connection) as queries:
        response = worker.post(
            prefix + f"work-items/{issue.pk}/children/",
            {
                "name": "Subtask",
                "requirements": "Implement the header",
                "definition_of_done": [{"description": "Header is visible"}],
            },
            format="json",
        )
    assert response.status_code == 201, response.data
    # A project-wide rollout holds the advisory lock while waiting for inherited issue rows.
    statements = [query["sql"] for query in queries]
    project_lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock(" in sql)
    issue_lock = next(i for i, sql in enumerate(statements) if 'FROM "issues"' in sql and "FOR UPDATE" in sql)
    assert project_lock < issue_lock


@pytest.mark.parametrize("override", [False, True])
def test_round_trip_keeps_required_children_and_blocking_questions(execution, execution_child, override):
    _, human, project, issue, _, *_, prefix = execution
    worker, _, child = execution_child
    asked = worker.post(
        prefix + f"work-items/{issue.pk}/questions/", {"text": "Which layout?", "blocking": True}, format="json"
    )
    assert asked.status_code == 201, asked.data
    if override:
        assert change(human, issue, "manual").status_code == 200
    else:
        policy(execution, "manual")
    issue.refresh_from_db()
    edited = human.patch(
        tasks(project) + f"{issue.pk}/",
        {"expected_revision": issue.spec_revision, "requirements": "Keep the layout accessible"},
        format="json",
    )
    assert edited.status_code == 200, edited.data
    issue.refresh_from_db()
    if override:
        assert change(human, issue, "inherit").status_code == 200
    else:
        policy(execution, "agent")
    run = AgentRun.objects.get(pk=claim(execution))
    assert RunTarget.objects.filter(run=run, issue=child).exists()
    assert run.contract.children.filter(issue=child, required=True, spec_revision=run.spec_revision).exists()
    assert run.contract.questions.get(pk=asked.data["id"]).spec_revision == run.spec_revision
    assert run.contract.status == "awaiting_input"


def test_child_reports_its_parents_manual_mode(execution, execution_child):
    _, human, _, issue, *_ = execution
    _, _, child = execution_child
    assert child.effective_execution_mode == "agent"
    assert change(human, issue, "manual").status_code == 200
    child.refresh_from_db()
    assert child.effective_execution_mode == "manual"


def test_personal_upsert_can_repeat_an_explicit_manual_choice(manual, api_key_client):
    _, project, *_ = manual
    url = f"/api/v1/workspaces/{project.workspace.slug}/projects/{project.pk}/work-items/upsert/"
    data = {"external_id": "sync", "external_source": "sync", "name": "Task", "execution_mode": "manual"}
    assert api_key_client.put(url, data, format="json").status_code == 201
    updated = api_key_client.put(url, {**data, "name": "Edited"}, format="json")
    assert updated.status_code == 200, updated.data
    assert updated.data["execution_mode"] == "manual" and updated.data["name"] == "Edited"
    denied = api_key_client.put(url, {**data, "execution_mode": "inherit"}, format="json")
    assert denied.status_code == 403
