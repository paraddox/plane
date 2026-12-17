"""Project execution defaults and work-item overrides."""

from django.db import connection
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from plane.db.models import (
    AgentProjectAccess,
    APIToken,
    Issue,
    ProjectExecutionPolicy,
    ProjectMember,
    WorkItemContract,
    WorkspaceMember,
)
from plane.utils.uuid import convert_uuid_to_integer


def agents_configured(project):
    members = ProjectMember.objects.filter(project=project, is_active=True, role__gte=15).values("member_id")
    workspace_members = WorkspaceMember.objects.filter(workspace=project.workspace, is_active=True).values("member_id")
    access = AgentProjectAccess.objects.filter(
        project=project, is_active=True, agent__is_active=True, agent__is_bot=True, agent_id__in=members
    ).filter(agent_id__in=workspace_members)
    if not access.filter(role="worker").exists():
        return False
    return APIToken.objects.filter(
        Q(expired_at__isnull=True) | Q(expired_at__gt=timezone.now()),
        workspace=project.workspace,
        project=project,
        purpose="dispatcher",
        user_id__in=access.filter(role="dispatcher").values("agent_id"),
        is_active=True,
        scopes__contains=["read", "write"],
    ).exists()


def require_setup(policy):
    if not policy or not policy.enabled or not agents_configured(policy.project):
        raise ValidationError({"execution_mode": "Enable execution and configure a main agent key and worker first."})


def ready_tasks(project_id):
    return WorkItemContract.objects.filter(
        project_id=project_id,
        project_id__in=ProjectExecutionPolicy.objects.filter(enabled=True).values("project_id"),
        status="ready",
        issue__deleted_at__isnull=True,
        issue__is_draft=False,
        issue__archived_at__isnull=True,
        issue__agent_child__isnull=True,
    ).exclude(issue__state__group__in=["completed", "cancelled", "triage"])


def current_dispatch(event):
    tasks = ready_tasks(event.project_id).filter(issue_id=event.issue_id)
    if event.spec_revision is not None:
        tasks = tasks.filter(spec_revision=event.spec_revision)
    return tasks.exists()


def lock_project_modes(project_id):
    # Serialize changes to inheritance with Issue.save's project-scoped creation lock.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [convert_uuid_to_integer(project_id)])


def initial_status(issue, *, check_setup=False):
    mode = issue.execution_mode
    if mode != "manual":
        policy = ProjectExecutionPolicy.objects.using("default").filter(project_id=issue.project_id).first()
        if mode == "inherit":
            mode = policy.default_mode if policy and policy.enabled else "manual"
        if mode == "agent" and check_setup:
            require_setup(policy)
    if mode == "manual":
        return WorkItemContract.Status.MANUAL
    return agent_status(issue)


def agent_status(issue):
    if issue.is_draft:
        return WorkItemContract.Status.DRAFT
    if issue.state_id and issue.state.group == "cancelled":
        return WorkItemContract.Status.CANCELLED
    return WorkItemContract.Status.READY


def apply_project_default(request, policy):
    from .contracts import switch_execution

    # Lock issues before contracts, just as claim, edit and merge do. Completed
    # items retain their history and pick up the current default on reopening.
    issues = (
        Issue.objects.select_for_update(of=("self",))
        .filter(project=policy.project, execution_mode="inherit", coordination_contract__isnull=False)
        .order_by("pk")
    )
    ids = list(issues.values_list("pk", flat=True))
    contracts = (
        WorkItemContract.objects.select_for_update(of=("self",))
        .filter(project=policy.project, issue_id__in=ids, issue__archived_at__isnull=True)
        .exclude(issue__state__group__in=["completed", "cancelled"])
        .select_related("issue__state", "project")
        .order_by("issue_id")
    )
    if policy.default_mode == "agent":
        contracts = contracts.filter(status="manual")
    else:
        contracts = contracts.exclude(status__in=["manual", "merged"])
    for contract in contracts:
        status = agent_status(contract.issue) if policy.default_mode == "agent" else "manual"
        switch_execution(request, contract, status)
