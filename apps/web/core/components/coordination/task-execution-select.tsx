import useSWR from "swr";
import type { TExecutionMode, TTaskExecutionMode } from "@plane/types";
import { CoordinationService } from "@/services/coordination.service";
import { coordinationError } from "./helpers";

const service = new CoordinationService();
type Props = {
  workspaceSlug: string;
  projectId: string;
  value?: TTaskExecutionMode;
  effectiveMode?: TExecutionMode;
  onChange: (mode: TTaskExecutionMode) => void;
  disabled?: boolean;
};

export function TaskExecutionSelect({ workspaceSlug, projectId, value, effectiveMode, onChange, disabled }: Props) {
  const { data: policy, error } = useSWR(["coordination-policy", workspaceSlug, projectId], () =>
    service.policy(workspaceSlug, projectId)
  );
  const available = policy?.enabled && policy.agents_configured;
  const mode = value === "inherit" && effectiveMode ? effectiveMode : policy?.default_mode;
  const usesAgent = value === "agent" || (value !== "manual" && mode === "agent");
  return (
    <div className="min-w-0">
      <select
        aria-label="Execution mode"
        className="w-full min-w-0 rounded bg-transparent py-1 text-body-sm-regular"
        title={available ? "Execution mode" : "Agent mode requires project setup in Agent coordination"}
        value={value ?? "inherit"}
        disabled={disabled || !policy || !!error}
        onChange={(event) => onChange(event.target.value as TTaskExecutionMode)}
      >
        <option value="inherit" disabled={value === "manual" && mode === "agent" && !available}>
          {!mode ? "Project default" : mode === "agent" ? "Default: Agent" : "Default: Manual"}
        </option>
        <option value="manual">Manual</option>
        <option value="agent" disabled={!available}>
          Agent
        </option>
      </select>
      {usesAgent && policy && !available && !error && (
        <p role="status" className="break-words text-secondary">
          Agent mode is unavailable in this project.
        </p>
      )}
      {error && (
        <p role="alert" className="break-words text-danger-primary">
          {coordinationError(error)}
        </p>
      )}
    </div>
  );
}
