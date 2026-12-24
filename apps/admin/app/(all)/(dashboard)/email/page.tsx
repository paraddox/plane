/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 */

import { useState } from "react";
import { observer } from "mobx-react";
import useSWR from "swr";
import { Button } from "@plane/propel/button";
import { cn } from "@plane/utils";
import { PageWrapper } from "@/components/common/page-wrapper";
import { useInstance } from "@/hooks/store";
import { ActivationEmails } from "./activation-emails";
import { InstanceEmailForm } from "./email-config-form";
import { mailService } from "./mail-service";
import { MicrosoftMailForm } from "./microsoft-mail-form";

const InstanceEmailPage = observer(function InstanceEmailPage() {
  const { fetchInstanceConfigurations, formattedConfig, disableEmail } = useInstance();
  const saved = useSWR("INSTANCE_CONFIGURATIONS", () => fetchInstanceConfigurations());
  const microsoft = useSWR("MICROSOFT365_EMAIL", () => mailService.microsoftMail());
  const [activations, setActivations] = useState(false);
  const [provider, setProvider] = useState<"smtp" | "graph">();
  const [confirmSwitch, setConfirmSwitch] = useState(false);
  const [confirmDisable, setConfirmDisable] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const config = microsoft.data;
  const active = config?.active;
  const smtp = Boolean(formattedConfig?.EMAIL_HOST) && !active;
  const selected = provider ?? (smtp ? "smtp" : "graph");
  const switching = (selected === "smtp" && !!active) || (selected === "graph" && smtp);
  const expired = active && Date.parse(active.expires_at) <= Date.now();

  async function refresh() {
    await Promise.all([saved.mutate(), microsoft.mutate()]);
  }

  async function disable() {
    setBusy(true);
    setError("");
    try {
      await disableEmail();
      await refresh();
      setConfirmDisable(false);
    } catch {
      setError("Could not disable email. Check the current settings.");
    } finally {
      setBusy(false);
    }
  }

  const status = active
    ? `Microsoft 365 · ${active.sender}`
    : smtp
      ? `SMTP · ${formattedConfig?.EMAIL_FROM}`
      : "Delivery off";
  return (
    <PageWrapper
      customHeader={
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <h1 className="text-h5-semibold text-primary">Email</h1>
            {config && formattedConfig && (
              <div className="flex items-center gap-2 text-body-sm-regular text-secondary">
                <span
                  className={cn(
                    "size-2 shrink-0 rounded-full",
                    expired ? "bg-danger-primary" : active || smtp ? "bg-success-primary" : "bg-layer-disabled"
                  )}
                />
                <span className="break-all">
                  {config.managed ? status : "Managed by environment"}
                  {expired && " · Certificate expired"}
                </span>
              </div>
            )}
          </div>
          {formattedConfig?.REQUIRE_EMAIL_CODE === "1" ? (
            <span className="text-13 text-secondary">Required for two-step verification</span>
          ) : (
            config?.managed &&
            (smtp || active) &&
            !confirmDisable && (
              <Button size="lg" variant="secondary" disabled={busy} onClick={() => setConfirmDisable(true)}>
                Disable email
              </Button>
            )
          )}
        </div>
      }
    >
      <div className="max-w-3xl space-y-5 pb-8 text-13 text-primary">
        {confirmDisable ? (
          <div className="flex flex-wrap items-center gap-3">
            <span>Disable delivery and remove saved email credentials?</span>
            <Button variant="secondary" disabled={busy} onClick={() => setConfirmDisable(false)}>
              Cancel
            </Button>
            <Button variant="error-fill" loading={busy} onClick={() => void disable()}>
              Disable and remove
            </Button>
          </div>
        ) : (
          <>
            <div className="flex gap-5 border-b border-subtle">
              {["Delivery", "Account activations"].map((label, index) => (
                <button
                  type="button"
                  key={label}
                  aria-pressed={activations === Boolean(index)}
                  className={cn(
                    "border-b-2 pb-2 font-medium",
                    activations === Boolean(index)
                      ? "border-accent-strong text-accent-primary"
                      : "border-transparent text-secondary hover:text-primary"
                  )}
                  onClick={() => setActivations(Boolean(index))}
                  disabled={busy}
                >
                  {label}
                </button>
              ))}
            </div>
            {saved.error || microsoft.error ? (
              <Button variant="secondary" onClick={() => void refresh()}>
                Retry loading email settings
              </Button>
            ) : !config || !formattedConfig ? (
              <p role="status">Loading email settings...</p>
            ) : activations ? (
              <ActivationEmails onBusy={setBusy} />
            ) : (
              config.managed && (
                <>
                  <div
                    className="flex w-fit gap-1 rounded-md border border-subtle bg-layer-1 p-1"
                    role="group"
                    aria-label="Email provider"
                  >
                    {(["graph", "smtp"] as const).map((id) => (
                      <button
                        type="button"
                        key={id}
                        disabled={busy}
                        aria-pressed={selected === id}
                        className={cn(
                          "rounded-sm px-3 py-1.5 font-medium",
                          selected === id
                            ? "bg-surface-1 text-accent-primary shadow-raised-100"
                            : "text-secondary hover:text-primary"
                        )}
                        onClick={() => {
                          setProvider(id);
                          setConfirmSwitch(false);
                        }}
                      >
                        {id === "graph" ? "Microsoft 365" : "SMTP"}
                      </button>
                    ))}
                  </div>
                  {switching && (
                    <label className="flex items-start gap-2 text-secondary">
                      <input
                        type="checkbox"
                        className="mt-0.5 size-4 shrink-0"
                        disabled={busy}
                        checked={confirmSwitch}
                        onChange={(event) => setConfirmSwitch(event.target.checked)}
                      />
                      Replace {active ? "Microsoft 365" : "SMTP"} and remove its saved credentials when I save.
                    </label>
                  )}
                  {selected === "smtp" ? (
                    <InstanceEmailForm
                      key={String(smtp)}
                      config={formattedConfig}
                      onSaved={refresh}
                      onBusy={setBusy}
                      canSave={!switching || confirmSwitch}
                    />
                  ) : (
                    <MicrosoftMailForm
                      settings={config}
                      canSave={!switching || confirmSwitch}
                      onUpdate={async (next) => {
                        await microsoft.mutate(next, false);
                        await saved.mutate();
                      }}
                      onBusy={setBusy}
                    />
                  )}
                </>
              )
            )}
          </>
        )}
        {error && (
          <p role="alert" className="text-danger-primary">
            {error}
          </p>
        )}
      </div>
    </PageWrapper>
  );
});

export const meta = () => [{ title: "Email Settings - God Mode" }];
export default InstanceEmailPage;
