/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 */

import { useState } from "react";
import { Download, FileKey2, Send } from "lucide-react";
import { Button } from "@plane/propel/button";
import type { TMicrosoftMailSettings, TMicrosoftSender } from "@plane/types";
import { Input } from "@plane/ui";
import { mailError, mailService } from "./mail-service";

type Props = {
  settings: TMicrosoftMailSettings;
  canSave: boolean;
  onUpdate: (next: TMicrosoftMailSettings) => Promise<void>;
  onBusy: (busy: boolean) => void;
};

const fields = [
  ["tenant_id", "Directory (tenant) ID"],
  ["client_id", "Application (client) ID"],
  ["sender", "Sender email (mailbox UPN)"],
  ["sender_name", "Sender name (optional)"],
] as const;

export function MicrosoftMailForm({ settings, canSave, onUpdate, onBusy }: Props) {
  const { active, pending } = settings;
  const [values, setValues] = useState({
    tenant_id: active?.tenant_id ?? "",
    client_id: active?.client_id ?? "",
    sender: active?.sender ?? "",
    sender_name: active?.sender_name ?? "",
  });
  const [expiration, setExpiration] = useState("");
  const [replace, setReplace] = useState(false);
  const [usePending, setUsePending] = useState(Boolean(pending));
  const [recipient, setRecipient] = useState("");
  const [showTest, setShowTest] = useState(false);
  const [busy, setBusy] = useState<"generate" | "enable" | "check" | "test">();
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const certificate = usePending && pending ? pending : (active ?? pending);
  const sender: TMicrosoftSender = { ...values, fingerprint: certificate?.fingerprint ?? "" };
  const expired = certificate && Date.parse(certificate.expires_at) <= Date.now();
  const ready = Boolean(
    certificate && !expired && values.tenant_id.trim() && values.client_id.trim() && values.sender.trim()
  );
  const changed =
    !active || active.fingerprint !== certificate?.fingerprint || fields.some(([key]) => active[key] !== values[key]);

  function clearStatus() {
    setMessage("");
    setError("");
  }

  async function submit(action: NonNullable<typeof busy>) {
    if (busy || (action === "enable" && !canSave)) return;
    setBusy(action);
    onBusy(true);
    clearStatus();
    try {
      if (action === "generate") {
        const next = await mailService.configureMicrosoftMail({ action, expires_on: expiration });
        await onUpdate(next);
        setExpiration("");
        setUsePending(true);
        setReplace(false);
      } else if (action === "enable") {
        const next = await mailService.configureMicrosoftMail({ action, ...sender });
        await onUpdate(next);
        setUsePending(false);
        setMessage("Microsoft 365 delivery enabled.");
      } else if (action === "test") {
        const result = await mailService.checkMicrosoftMail({ action, ...sender, receiver_email: recipient.trim() });
        setMessage(result.message);
        setShowTest(false);
        setRecipient("");
      } else {
        const result = await mailService.checkMicrosoftMail({ action, ...sender });
        setMessage(result.message + " Mailbox permissions have not been tested.");
      }
    } catch (reason) {
      setError(mailError(reason, "Could not complete the Microsoft 365 request."));
    } finally {
      setBusy(undefined);
      onBusy(false);
    }
  }

  return (
    <fieldset disabled={!!busy} className="min-w-0 space-y-6">
      <div className="grid gap-x-6 gap-y-4 sm:grid-cols-2">
        {fields.map(([name, label]) => (
          <label key={name} className="min-w-0 space-y-1.5">
            <span className="font-medium">{label}</span>
            <Input
              className="w-full"
              name={name}
              value={values[name]}
              type={name === "sender" ? "email" : "text"}
              onChange={(event) => {
                clearStatus();
                setValues({ ...values, [name]: event.target.value });
              }}
            />
          </label>
        ))}
      </div>
      <section className="space-y-3 border-y border-subtle py-5">
        <h2 className="flex items-center gap-2 font-medium">
          <FileKey2 className="size-4 text-secondary" />
          Application certificate
        </h2>
        {certificate && (
          <div className="space-y-2">
            {pending && active && (
              <select
                aria-label="Certificate"
                value={usePending ? "pending" : "active"}
                onChange={(event) => {
                  setUsePending(event.target.value === "pending");
                  clearStatus();
                }}
                className="rounded-md border border-subtle bg-layer-2 p-2"
              >
                <option value="active">Current certificate</option>
                <option value="pending">Replacement certificate</option>
              </select>
            )}
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0 space-y-1">
                <p className={expired ? "text-danger-primary" : "text-secondary"}>
                  {certificate === pending ? "Pending" : "Active"} · {expired ? "Expired" : "Expires"}{" "}
                  {certificate.expires_at.slice(0, 10)} UTC
                </p>
                <p className="font-mono text-11 break-all text-tertiary">SHA-256: {certificate.fingerprint}</p>
              </div>
              <a
                className="inline-flex items-center gap-1 font-medium text-accent-primary hover:underline"
                download="plane-microsoft365.cer"
                href={`data:application/pkix-cert;charset=utf-8,${encodeURIComponent(certificate.certificate)}`}
              >
                <Download className="size-4" />
                Download public certificate
              </a>
            </div>
          </div>
        )}
        {!certificate || replace ? (
          <div className="flex flex-wrap items-end gap-3">
            <label htmlFor="certificate-expiry" className="space-y-1.5">
              <span>Expiration date (UTC)</span>
              <Input
                id="certificate-expiry"
                type="date"
                value={expiration}
                onChange={(event) => setExpiration(event.target.value)}
              />
            </label>
            <Button
              size="xl"
              variant="secondary"
              disabled={!expiration}
              loading={busy === "generate"}
              onClick={() => void submit("generate")}
            >
              {pending ? "Replace pending certificate" : "Generate certificate"}
            </Button>
            {replace && (
              <Button size="xl" variant="secondary" onClick={() => setReplace(false)}>
                Cancel
              </Button>
            )}
          </div>
        ) : (
          <Button size="lg" variant="secondary" onClick={() => setReplace(true)}>
            New certificate
          </Button>
        )}
      </section>
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="xl"
            disabled={!ready}
            loading={busy === "check"}
            onClick={() => void submit("check")}
          >
            Test connection
          </Button>
          <Button
            variant="secondary"
            size="xl"
            disabled={!ready}
            onClick={() => {
              setShowTest(!showTest);
              clearStatus();
            }}
          >
            Send test email
          </Button>
          <Button
            size="xl"
            loading={busy === "enable"}
            disabled={!canSave || !ready || !changed}
            onClick={() => void submit("enable")}
          >
            {active ? "Save changes" : "Enable Microsoft 365"}
          </Button>
        </div>
        {showTest && (
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (ready && !busy) void submit("test");
            }}
          >
            <label htmlFor="test-recipient" className="min-w-0 flex-1 space-y-1.5">
              <span>Test recipient</span>
              <Input
                id="test-recipient"
                required
                type="email"
                className="w-full"
                value={recipient}
                onChange={(event) => setRecipient(event.target.value)}
              />
            </label>
            <Button
              type="submit"
              prependIcon={<Send />}
              size="xl"
              disabled={!ready || !recipient.trim()}
              loading={busy === "test"}
            >
              Send
            </Button>
          </form>
        )}
        {message && (
          <p role="status" className="text-secondary">
            {message}
          </p>
        )}
        {error && (
          <p role="alert" className="text-danger-primary">
            {error}
          </p>
        )}
      </div>
    </fieldset>
  );
}
