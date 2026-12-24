/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useState } from "react";
import { observer } from "mobx-react";
import { ShieldCheck } from "lucide-react";
import { Button } from "@plane/propel/button";
import { Input } from "@plane/ui";
import { useInstance } from "@/hooks/store";
import { mailError, mailService } from "../email/mail-service";

type Confirmation = { email: string; target: "enable" | "disable" };

export const EmailVerificationSettings = observer(function EmailVerificationSettings({
  disabled,
}: {
  disabled: boolean;
}) {
  const { formattedConfig, fetchInstanceConfigurations } = useInstance();
  const [challenge, setChallenge] = useState<Confirmation>();
  const [code, setCode] = useState("");
  const [pending, setPending] = useState<"send" | "confirm">();
  const [error, setError] = useState("");
  const enabled = formattedConfig?.REQUIRE_EMAIL_CODE === "1";
  const ready = formattedConfig?.ENABLE_EMAIL_PASSWORD === "1" && formattedConfig?.ENABLE_MAGIC_LINK_LOGIN === "0";
  const busy = disabled || Boolean(pending);

  function cancel() {
    setChallenge(undefined);
    setCode("");
    setError("");
  }

  async function send() {
    setPending("send");
    setError("");
    try {
      const result = await mailService.requestEmailVerification();
      if (result.target !== (enabled ? "disable" : "enable")) {
        cancel();
        await fetchInstanceConfigurations();
        setError("Authentication settings changed. Check the current setting and try again.");
        return;
      }
      setChallenge(result);
      setCode("");
    } catch (reason) {
      setError(mailError(reason, "Could not send a verification code."));
    } finally {
      setPending(undefined);
    }
  }

  async function confirm() {
    if (!challenge || busy) return;
    setPending("confirm");
    setError("");
    try {
      await mailService.confirmEmailVerification(challenge.target, code);
      cancel();
      await fetchInstanceConfigurations();
    } catch (reason) {
      setError(mailError(reason, "Could not confirm the change. Check the current setting and try again."));
    } finally {
      setPending(undefined);
    }
  }

  return (
    <section aria-label="Email two-step verification" className="space-y-3 border-t border-subtle pt-4 pr-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 flex-1 basis-64">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-16 font-medium">Email two-step verification</h2>
            <span className={enabled ? "text-13 text-success-primary" : "text-13 text-tertiary"}>
              {enabled ? "On" : "Off"}
            </span>
          </div>
          <p className="mt-1 text-13 text-secondary">
            {enabled
              ? "Members and admins need an email code after their password unless the browser is trusted."
              : ready
                ? "Require an email code after the password for members and admins. Users can choose to trust a browser."
                : "Requires Passwords to be on and Unique codes to be off."}
          </p>
        </div>
        {!challenge && (
          <Button
            variant="secondary"
            size="lg"
            disabled={busy || (!ready && !enabled)}
            loading={pending === "send"}
            onClick={() => void send()}
          >
            <ShieldCheck className="size-4" />
            {enabled ? "Send code to turn off" : "Send setup code"}
          </Button>
        )}
      </div>
      {challenge && (
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            void confirm();
          }}
        >
          <label htmlFor="policy-code" className="block text-13 text-secondary">
            Code sent to <strong className="break-all">{challenge.email}</strong>
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              id="policy-code"
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              maxLength={6}
              placeholder="Six-digit code"
              className="w-40"
              value={code}
              disabled={busy}
              onChange={(event) => setCode(event.target.value.replace(/\D/g, ""))}
            />
            <Button
              type="submit"
              variant={challenge.target === "enable" ? "primary" : "error-fill"}
              disabled={busy || code.length !== 6}
              loading={pending === "confirm"}
            >
              {challenge.target === "enable" ? "Enable verification" : "Turn off verification"}
            </Button>
            <Button type="button" variant="secondary" disabled={busy} onClick={cancel}>
              Cancel
            </Button>
            <button type="button" className="text-13 text-accent-primary" disabled={busy} onClick={() => void send()}>
              {pending === "send" ? "Sending..." : "Resend code"}
            </button>
          </div>
        </form>
      )}
      {error && (
        <p role="alert" className="text-13 text-danger-primary">
          {error}
        </p>
      )}
    </section>
  );
});
