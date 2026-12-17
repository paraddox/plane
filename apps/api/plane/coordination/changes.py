"""Task feedback events shared by browser and machine write paths."""

from crum import get_current_user
from django.db.models import Q


def emit_task_change(issue_id, kind, *, actor=None, payload=None, previous_state_id=None):
    from plane.db.models import State, WorkItemContract
    from .contracts import emit_event, emit_ready

    contract = (
        WorkItemContract.objects.filter(Q(issue_id=issue_id) | Q(children__issue_id=issue_id))
        .select_related("project", "issue")
        .first()
    )
    if not contract or contract.issue.is_draft or contract.status in ("draft", "manual"):
        return
    current_user = get_current_user()
    if current_user is not None and current_user.is_authenticated:
        actor = current_user
    from plane.db.models import Issue

    issue = contract.issue if contract.issue_id == issue_id else Issue.all_objects.get(pk=issue_id)
    # Intake acceptance saves the issue directly, outside the normal task serializer.
    if (
        previous_state_id
        and contract.status == "ready"
        and contract.issue_id == issue.pk
        and State.triage_objects.filter(pk=previous_state_id).exists()
    ):
        emit_ready(contract, actor, issue)
    return emit_event(
        contract.project, kind, actor=actor, issue=issue, revision=contract.spec_revision, payload=payload
    )
