# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import pytest

from plane.db.models import DeployBoard, FileAsset, Issue, IssueReaction, IssueVote, Project, State, User


@pytest.fixture
def published_issue(workspace):
    project = Project.objects.create(workspace=workspace, name="Roadmap", identifier="ROAD")
    state = State.objects.create(project=project, name="Todo", group="unstarted", default=True)
    issue = Issue.objects.create(project=project, state=state, name="Feedback")
    board = DeployBoard.objects.create(
        workspace=workspace,
        project=project,
        entity_name="project",
        entity_identifier=project.pk,
        is_votes_enabled=True,
        is_reactions_enabled=True,
    )
    return issue, f"/api/public/anchor/{board.anchor}/issues/"


@pytest.mark.parametrize("detail", [False, True])
def test_empty_feedback_is_an_array(api_client, published_issue, detail):
    issue, url = published_issue
    response = api_client.get(f"{url}{issue.pk}/" if detail else url)
    assert response.status_code == 200
    data = response.json() if detail else response.json()["results"][0]
    assert data["vote_items"] == []
    assert data["reaction_items"] == []


def test_reactions_use_the_reacting_members_avatar(api_client, published_issue, create_user):
    issue, url = published_issue
    voter = User.objects.create(username="voter", email="voter@example.org", avatar="https://example.org/voter")
    create_user.avatar_asset = FileAsset.objects.create(
        user=create_user, asset="avatar.png", is_uploaded=True, entity_type=FileAsset.EntityTypeContext.USER_AVATAR
    )
    create_user.save(update_fields=["avatar_asset"])
    IssueVote.objects.create(project=issue.project, issue=issue, actor=voter)
    IssueReaction.objects.create(project=issue.project, issue=issue, actor=create_user, reaction="thumbsup")

    for data in (api_client.get(url).json()["results"][0], api_client.get(f"{url}{issue.pk}/").json()):
        assert data["vote_items"][0]["actor_details"]["avatar_url"] == voter.avatar
        assert data["reaction_items"][0]["actor_details"]["avatar_url"] == create_user.avatar_url
