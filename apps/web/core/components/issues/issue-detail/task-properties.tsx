import { useState } from "react";
import { Package, Workflow } from "lucide-react";
import { observer } from "mobx-react";
import type { TContractInput } from "@plane/types";
import { SidebarPropertyListItem } from "@/components/common/layout/sidebar/property-list-item";
import { TaskExecutionSelect } from "@/components/coordination/task-execution-select";
import { TaskReleaseSelect } from "@/components/coordination/task-release-select";
import { coordinationError } from "@/components/coordination/helpers";
import { useTaskPermissions } from "@/hooks/store/use-task-permissions";
import { useTaskOverview } from "@/hooks/use-task-overview";
import { CoordinationService } from "@/services/coordination.service";
import { useTaskWriteState } from "@/hooks/use-task-write-state";

const service = new CoordinationService();
type Props = { workspaceSlug: string; projectId: string; issueId: string; disabled: boolean; closed: boolean };

export const IssueTaskProperties = observer(function IssueTaskProperties({
  workspaceSlug,
  projectId,
  issueId,
  disabled,
  closed,
}: Props) {
  const { canAdmin, canEditIntent, isOwner } = useTaskPermissions(workspaceSlug, projectId, issueId);
  const writeState = useTaskWriteState(workspaceSlug, projectId, issueId);
  const { data, mutate } = useTaskOverview(workspaceSlug, projectId, issueId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const contract = data?.contract;
  const readOnly =
    disabled ||
    busy ||
    writeState.pending ||
    !contract ||
    !!data?.inherited_from ||
    !canEditIntent ||
    ["merging", "merged"].includes(contract.status);
  async function change(values: Pick<TContractInput, "execution_mode" | "release_id">) {
    if (!contract) return;
    setBusy(true);
    setError("");
    await writeState.begin();
    try {
      await service.updateTask(workspaceSlug, projectId, issueId, {
        ...values,
        expected_revision: contract.spec_revision,
      });
      await mutate();
    } catch (failure) {
      setError(coordinationError(failure));
      await mutate();
    } finally {
      await writeState.end();
      setBusy(false);
    }
  }
  return (
    <>
      <SidebarPropertyListItem icon={Workflow} label="Execution" childrenClassName="min-w-0">
        {data?.inherited_from ? (
          <span className="text-body-sm-regular">Parent task</span>
        ) : (
          <TaskExecutionSelect
            workspaceSlug={workspaceSlug}
            projectId={projectId}
            value={contract?.execution_mode}
            effectiveMode={contract?.status === "manual" ? "manual" : "agent"}
            onChange={(execution_mode) => void change({ execution_mode })}
            disabled={readOnly || closed || !(isOwner || canAdmin)}
          />
        )}
      </SidebarPropertyListItem>
      <SidebarPropertyListItem icon={Package} label="Release" childrenClassName="min-w-0">
        <TaskReleaseSelect
          workspaceSlug={workspaceSlug}
          projectId={projectId}
          value={contract?.release ?? null}
          onChange={(release_id) => void change({ release_id })}
          disabled={readOnly}
        />
      </SidebarPropertyListItem>
      {error && (
        <p role="alert" className="break-words text-danger-primary">
          {error}
        </p>
      )}
    </>
  );
});
