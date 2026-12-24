/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 */

import { useState } from "react";
import { CheckCircle2, FileUp, Send } from "lucide-react";
import { Button } from "@plane/propel/button";
import type { TActivationPreview } from "@plane/types";
import { mailError, mailService } from "./mail-service";

type Props = { onBusy: (busy: boolean) => void };

export function ActivationEmails({ onBusy }: Props) {
  const [roster, setRoster] = useState<TActivationPreview & { receipt: string }>();
  const [selected, setSelected] = useState<string[]>([]);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [submitted, setSubmitted] = useState(0);
  const recipients = roster?.recipients ?? [];
  const eligible = recipients.filter((user) => !user.submitted);
  const chosen = eligible.filter((user) => selected.includes(user.id));

  function loading(value: boolean) {
    setBusy(value);
    onBusy(value);
  }

  async function review(file: File) {
    loading(true);
    setRoster(undefined);
    setSelected([]);
    setError("");
    setSubmitted(0);
    try {
      // Only the signed receipt leaves the browser, never the existing activation URLs.
      const content: unknown = JSON.parse(await file.text());
      if (
        !content ||
        typeof content !== "object" ||
        !("receipt" in content) ||
        typeof content.receipt !== "string" ||
        !content.receipt
      ) {
        setError("The file does not contain a signed activation receipt.");
        return;
      }
      const preview = await mailService.previewActivations(content.receipt);
      setRoster({ ...preview, receipt: content.receipt });
    } catch (reason) {
      setError(mailError(reason, "Could not read the activation file."));
    } finally {
      loading(false);
    }
  }

  async function send() {
    if (!confirming || !roster?.can_send || !chosen.length || busy) return;
    loading(true);
    setError("");
    setSubmitted(0);
    try {
      for (const user of chosen) {
        try {
          // Stop at the first rejection; only one request can be in flight.
          // oxlint-disable-next-line no-await-in-loop
          await mailService.sendActivation({
            receipt: roster.receipt,
            user_id: user.id,
            confirm_email: user.email,
            site: roster.site,
          });
        } catch (reason) {
          setError(`Stopped at ${user.email}. ${mailError(reason, "Check the mailbox before retrying.")}`);
          break;
        }
        setRoster(
          (current) =>
            current && {
              ...current,
              recipients: current.recipients.map((row) => (row.id === user.id ? { ...row, submitted: true } : row)),
            }
        );
        setSubmitted((total) => total + 1);
        setSelected((ids) => ids.filter((id) => id !== user.id));
      }
    } finally {
      setConfirming(false);
      loading(false);
    }
  }

  return (
    <div className="space-y-4">
      {!confirming && (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 className="font-medium">Imported accounts</h2>
          <label className="inline-flex cursor-pointer items-center gap-2 rounded-md border border-subtle bg-layer-2 px-3 py-1.5 font-medium focus-within:ring-2 hover:bg-layer-1">
            <FileUp className="size-4" /> {roster ? "Change activation file" : "Choose activation file"}
            <input
              type="file"
              accept=".json,application/json"
              className="sr-only"
              disabled={busy}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void review(file);
              }}
            />
          </label>
        </div>
      )}
      {busy && !confirming && <p role="status">Checking accounts...</p>}
      {roster && (
        <>
          <div className="space-y-1">
            <h2 className="font-medium">{confirming ? "Confirm activation emails" : roster.workspace}</h2>
            <p className="break-all text-secondary">{roster.site}</p>
            {!confirming && (
              <p className="text-secondary">
                {eligible.length} eligible · {roster.skipped} excluded · {recipients.length - eligible.length} submitted
              </p>
            )}
            {!roster.can_send && (
              <p role="status" className="text-secondary">
                Preview only. Delivery requires an enabled provider and a public HTTPS site.
              </p>
            )}
          </div>
          {recipients.length > 0 && (
            <fieldset disabled={busy || !roster.can_send} className="min-w-0 space-y-3">
              {!confirming && (
                <label className="flex items-center gap-3 border-b border-subtle py-2 font-medium">
                  <input
                    type="checkbox"
                    className="size-4"
                    checked={chosen.length > 0 && chosen.length === eligible.length}
                    disabled={!eligible.length}
                    onChange={(event) => setSelected(event.target.checked ? eligible.map((user) => user.id) : [])}
                  />
                  Select all eligible ({eligible.length})
                </label>
              )}
              <ul className="max-h-96 divide-y divide-subtle overflow-y-auto">
                {(confirming ? chosen : recipients).map((user) => (
                  <li key={user.id}>
                    <label className="flex items-center gap-3 py-2">
                      {!confirming &&
                        (user.submitted ? (
                          <CheckCircle2 className="size-4 shrink-0 text-success-primary" aria-label="Submitted" />
                        ) : (
                          <input
                            type="checkbox"
                            className="size-4 shrink-0"
                            checked={selected.includes(user.id)}
                            onChange={(event) =>
                              setSelected(
                                event.target.checked ? [...selected, user.id] : selected.filter((id) => id !== user.id)
                              )
                            }
                          />
                        ))}
                      <span className="flex min-w-0 flex-1 flex-wrap justify-between gap-x-3 break-all">
                        <span>{user.name}</span>
                        <span className="text-secondary">{user.email}</span>
                      </span>
                    </label>
                  </li>
                ))}
              </ul>
              <div className="flex flex-wrap gap-2">
                {confirming ? (
                  <>
                    <Button size="xl" variant="secondary" onClick={() => setConfirming(false)}>
                      Back
                    </Button>
                    <Button size="xl" prependIcon={<Send />} loading={busy} onClick={() => void send()}>
                      Send activation emails ({chosen.length})
                    </Button>
                  </>
                ) : (
                  <Button
                    size="xl"
                    disabled={!chosen.length}
                    onClick={() => {
                      setConfirming(true);
                      setError("");
                      setSubmitted(0);
                    }}
                  >
                    Review selected ({chosen.length})
                  </Button>
                )}
              </div>
            </fieldset>
          )}
        </>
      )}
      {submitted > 0 && (
        <p role="status" className="text-secondary">
          Accepted by provider: {submitted}
        </p>
      )}
      {error && (
        <p role="alert" className="text-danger-primary">
          {error}
        </p>
      )}
    </div>
  );
}
