import useSWR from "swr";
import { CoordinationService } from "@/services/coordination.service";

const service = new CoordinationService();

export function useTaskOverview(workspaceSlug: string, projectId: string, issueId?: string) {
  const key = projectId && issueId ? (["task-coordination", workspaceSlug, projectId, issueId] as const) : null;
  return useSWR(key, ([, slug, project, issue]) => service.overview(slug, project, issue));
}
