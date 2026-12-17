/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useEffect, useState } from "react";
import { Check, Pencil, RefreshCw, Save } from "lucide-react";
import useSWR from "swr";
import { Button } from "@plane/propel/button";
import type { TExecutionMode, TProjectRelease } from "@plane/types";
import { CoordinationService } from "@/services/coordination.service";
import { coordinationError } from "./helpers";
import { ProjectAgents } from "./project-agents";

const service = new CoordinationService();
const field =
  "w-full min-w-0 rounded border border-subtle bg-surface-1 px-3 py-2 text-body-sm-regular disabled:opacity-60";
type Props = { workspaceSlug: string; projectId: string; canAdmin: boolean };

export function CoordinationProjectSettings({ workspaceSlug, projectId, canAdmin }: Props) {
  const {
    data: policy,
    error: policyError,
    mutate: refreshPolicy,
  } = useSWR(["coordination-policy", workspaceSlug, projectId], () => service.policy(workspaceSlug, projectId));
  const {
    data: releases,
    error: releaseError,
    mutate: refreshReleases,
  } = useSWR(["coordination-releases", workspaceSlug, projectId], () => service.releases(workspaceSlug, projectId));
  const {
    data: agents,
    error: agentError,
    mutate: refreshAgents,
  } = useSWR(["coordination-agents", workspaceSlug, projectId], () => service.agents(workspaceSlug, projectId));
  const [enabled, setEnabled] = useState(false);
  const [defaultMode, setDefaultMode] = useState<TExecutionMode>("manual");
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const [releaseId, setReleaseId] = useState<string | null>(null);
  const [identifier, setIdentifier] = useState("");
  const [releaseName, setReleaseName] = useState("");
  const [targetDate, setTargetDate] = useState("");
  const [releaseStatus, setReleaseStatus] = useState<TProjectRelease["status"]>("planned");
  const [description, setDescription] = useState("");

  useEffect(() => {
    if (!policy || dirty) return;
    setEnabled(policy.enabled);
    setDefaultMode(policy.default_mode);
  }, [policy, dirty]);

  const change = () => {
    setDirty(true);
    setSaved(false);
  };
  async function action(operation: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await operation();
    } catch (failure) {
      setError(coordinationError(failure));
    } finally {
      setBusy(false);
    }
  }
  function editRelease(row?: TProjectRelease) {
    setReleaseId(row?.id ?? null);
    setIdentifier(row?.identifier ?? "");
    setReleaseName(row?.name ?? "");
    setTargetDate(row?.target_date ?? "");
    setReleaseStatus(row?.status ?? "planned");
    setDescription(row?.description ?? "");
  }

  return (
    <div className="min-w-0 space-y-8 text-body-sm-regular">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-h5-medium">Agent Coordination</h1>
        <button
          type="button"
          className="grid size-8 place-items-center rounded hover:bg-layer-2"
          title="Refresh project coordination"
          aria-label="Refresh project coordination"
          disabled={busy}
          onClick={() => {
            void refreshPolicy();
            void refreshReleases();
            void refreshAgents();
          }}
        >
          <RefreshCw className="size-4" />
        </button>
      </header>
      {(error || policyError || releaseError || agentError) && (
        <p role="alert" className="break-words text-danger-primary">
          {error || coordinationError(policyError || releaseError || agentError)}
        </p>
      )}
      <section className="space-y-4 border-t border-subtle pt-5" aria-label="Execution policy">
        <h2 className="text-body-md-medium">Execution Policy</h2>
        {!policy ? (
          <p aria-busy={!policyError}>Loading policy...</p>
        ) : (
          <form
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              void action(async () => {
                const updated = await service.savePolicy(workspaceSlug, projectId, {
                  enabled,
                  default_mode: defaultMode,
                });
                await refreshPolicy(updated, { revalidate: false });
                setDirty(false);
                setSaved(true);
              });
            }}
          >
            <fieldset disabled={!canAdmin || busy} className="min-w-0 space-y-4">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(event) => {
                    setEnabled(event.target.checked);
                    if (!event.target.checked) setDefaultMode("manual");
                    change();
                  }}
                />
                Agent execution enabled
              </label>
              <fieldset className="space-y-2">
                <legend className="text-body-sm-medium">Default work item mode</legend>
                <div className="inline-flex rounded border border-subtle bg-layer-1 p-0.5">
                  {(["manual", "agent"] as const).map((mode) => (
                    <label key={mode} className="relative">
                      <input
                        type="radio"
                        name="default_mode"
                        className="peer sr-only"
                        value={mode}
                        checked={defaultMode === mode}
                        disabled={mode === "agent" && (!enabled || !policy.agents_configured)}
                        onChange={() => {
                          setDefaultMode(mode);
                          change();
                        }}
                      />
                      <span className="peer-checked:shadow-sm peer-focus-visible:ring-accent-primary block cursor-pointer rounded px-4 py-1 text-secondary peer-checked:bg-surface-1 peer-checked:text-primary peer-focus-visible:ring-2 peer-disabled:cursor-not-allowed peer-disabled:opacity-50">
                        {mode === "manual" ? "Manual" : "Agent"}
                      </span>
                    </label>
                  ))}
                </div>
                {enabled && !policy.agents_configured && (
                  <p role="status" className="text-tertiary">
                    Agent mode requires an active main agent key and a registered worker.
                  </p>
                )}
                {defaultMode !== policy.default_mode && (
                  <p role="status" className="text-secondary">
                    {defaultMode === "agent"
                      ? "Open work items using the project default will be queued for agents."
                      : "Open work items using the project default will switch to manual and stop any active runs."}
                  </p>
                )}
              </fieldset>
              <div className="flex flex-wrap items-center gap-3">
                <Button type="submit" disabled={!dirty}>
                  <Save className="size-4" />
                  Save policy
                </Button>
                {dirty && <span className="text-tertiary">Unsaved changes</span>}
                {saved && (
                  <span role="status" className="inline-flex items-center gap-1">
                    <Check className="size-4" />
                    Saved
                  </span>
                )}
              </div>
            </fieldset>
          </form>
        )}
      </section>
      <section className="space-y-4 border-t border-subtle pt-5" aria-label="Project releases">
        <h2 className="text-body-md-medium">Project Releases</h2>
        {!releases ? (
          <p>Loading releases...</p>
        ) : !releases.length ? (
          <p className="text-tertiary">No releases</p>
        ) : (
          <ul className="divide-y divide-subtle">
            {releases.map((row) => (
              <li key={row.id} className="flex min-w-0 flex-wrap items-center gap-3 py-3">
                <div className="min-w-0 flex-1">
                  <p className="break-words">
                    {row.identifier} / {row.name}
                  </p>
                  <p className="text-tertiary">
                    {row.status} / {row.target_date ?? "No target date"}
                  </p>
                </div>
                {canAdmin && (
                  <button
                    type="button"
                    className="grid size-8 shrink-0 place-items-center rounded hover:bg-layer-2"
                    title="Edit release"
                    aria-label={`Edit release ${row.identifier}`}
                    onClick={() => editRelease(row)}
                  >
                    <Pencil className="size-4" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
        {canAdmin && (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void action(async () => {
                const input = {
                  identifier,
                  name: releaseName,
                  target_date: targetDate || null,
                  description,
                  status: releaseStatus,
                };
                if (releaseId)
                  await service.updateRelease(workspaceSlug, projectId, releaseId, {
                    ...input,
                    status: releaseStatus,
                    description,
                  });
                else await service.createRelease(workspaceSlug, projectId, input);
                editRelease();
                await refreshReleases();
              });
            }}
          >
            <fieldset disabled={busy} className="min-w-0 space-y-3">
              <h3 className="text-body-sm-medium">{releaseId ? "Edit release" : "New release"}</h3>
              <div className="grid min-w-0 gap-3 sm:grid-cols-2">
                <label className="block min-w-0 space-y-1">
                  <span>Identifier</span>
                  <input
                    className={field}
                    required
                    value={identifier}
                    onChange={(event) => setIdentifier(event.target.value)}
                  />
                </label>
                <label className="block min-w-0 space-y-1">
                  <span>Release name</span>
                  <input
                    className={field}
                    required
                    value={releaseName}
                    onChange={(event) => setReleaseName(event.target.value)}
                  />
                </label>
                <label className="block min-w-0 space-y-1">
                  <span>Target date</span>
                  <input
                    className={field}
                    type="date"
                    value={targetDate}
                    onChange={(event) => setTargetDate(event.target.value)}
                  />
                </label>
                <label className="block min-w-0 space-y-1">
                  <span>Release status</span>
                  <select
                    aria-label="Release status"
                    className={field}
                    value={releaseStatus}
                    onChange={(event) => setReleaseStatus(event.target.value as TProjectRelease["status"])}
                  >
                    {["planned", "active", "released", "cancelled"].map((status) => (
                      <option key={status} value={status}>
                        {status}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <label className="block space-y-1">
                <span>Description</span>
                <textarea
                  className={field}
                  rows={2}
                  value={description}
                  onChange={(event) => setDescription(event.target.value)}
                />
              </label>
              <div className="flex flex-wrap gap-2">
                <Button type="submit">
                  <Save className="size-4" />
                  {releaseId ? "Save release" : "Create release"}
                </Button>
                {releaseId && (
                  <Button variant="secondary" type="button" onClick={() => editRelease()}>
                    Cancel
                  </Button>
                )}
              </div>
            </fieldset>
          </form>
        )}
      </section>
      <ProjectAgents
        key={`${workspaceSlug}/${projectId}`}
        workspaceSlug={workspaceSlug}
        projectId={projectId}
        canAdmin={canAdmin}
        agents={agents}
        onRefresh={() => Promise.all([refreshAgents(), refreshPolicy()])}
      />
    </div>
  );
}
