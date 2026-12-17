import useSWR from "swr";
import { CoordinationService } from "@/services/coordination.service";

const service = new CoordinationService();

export function useTaskOverview(workspaceSlug: string, projectId: string, issueId: string) {
  return useSWR(["task-coordination", workspaceSlug, projectId, issueId], () =>
    service.overview(workspaceSlug, projectId, issueId)
  );
}
