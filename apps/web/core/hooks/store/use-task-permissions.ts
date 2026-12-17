import { EUserPermissions, EUserPermissionsLevel } from "@plane/constants";
import { useTaskOverview } from "@/hooks/use-task-overview";
import { useIssueDetail } from "./use-issue-detail";
import { useProjectState } from "./use-project-state";
import { useUser, useUserPermissions } from "./user";

export function useTaskPermissions(workspaceSlug: string, projectId: string, issueId?: string) {
  const { data: user } = useUser();
  const {
    issue: { getIssueById },
  } = useIssueDetail();
  const { allowPermissions } = useUserPermissions();
  const { getStateById } = useProjectState();
  const issue = issueId ? getIssueById(issueId) : undefined;
  const { data } = useTaskOverview(workspaceSlug, projectId, issueId);
  if (!projectId || !issueId) return { canEditIntent: false, canChangeMode: false };
  const isOwner = !!user && (issue?.created_by === user.id || !!issue?.assignee_ids?.includes(user.id));
  const canAdmin = allowPermissions([EUserPermissions.ADMIN], EUserPermissionsLevel.PROJECT, workspaceSlug, projectId);
  const canEditIntent =
    (data?.contract.status === "manual" || isOwner || canAdmin) &&
    allowPermissions(
      [EUserPermissions.ADMIN, EUserPermissions.MEMBER],
      EUserPermissionsLevel.PROJECT,
      workspaceSlug,
      projectId
    );
  const state = issue && getStateById(issue.state_id);
  const canChangeMode =
    canEditIntent &&
    (isOwner || canAdmin) &&
    !!issue &&
    !issue.archived_at &&
    !issue.completed_at &&
    state?.group !== "completed" &&
    state?.group !== "cancelled" &&
    !!data &&
    !data.inherited_from &&
    !["merging", "merged"].includes(data.contract.status);
  return { canEditIntent, canChangeMode };
}
