"use client";

import { useState } from "react";
import { AuthShell } from "@/components/auth/auth-shell";
import { LogoutButton } from "@/components/auth/logout-button";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  mfaConnectionAwareMessage,
  mfaGenericErrorMessage,
  mfaVerifyErrorMessage,
} from "@/lib/auth/messages";
import { normalizeTotpCode, validateTotpCode } from "@/lib/auth/mfa-code";
import type { VerifiedTotpChoice } from "@/lib/auth/mfa-setup";
import { safeRedirectPath } from "@/lib/auth/safe-redirect";
import { createClient } from "@/lib/supabase/client";

export function MfaVerifyForm({
  choices,
}: {
  choices: VerifiedTotpChoice[];
}) {
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [code, setCode] = useState("");
  const [codeError, setCodeError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const selected = choices[selectedIndex] ?? choices[0];
  const otherIndex =
    choices.length > 1 ? (selectedIndex + 1) % choices.length : null;
  const otherLabel =
    otherIndex === null ? null : choices[otherIndex]?.label ?? null;

  function switchAuthenticator() {
    if (otherIndex === null) {
      return;
    }
    setSelectedIndex(otherIndex);
    setCode("");
    setCodeError(null);
    setFormError(null);
  }

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected) {
      return;
    }

    const nextCodeError = validateTotpCode(code);
    setCodeError(nextCodeError);
    setFormError(null);
    if (nextCodeError) {
      return;
    }

    setPending(true);
    const supabase = createClient();
    const normalized = normalizeTotpCode(code);
    const factorId = selected.id;

    const { data: challenge, error: challengeError } =
      await supabase.auth.mfa.challenge({ factorId });
    if (challengeError || !challenge) {
      setFormError(
        mfaConnectionAwareMessage(challengeError, mfaGenericErrorMessage()),
      );
      setPending(false);
      return;
    }

    const { error: verifyError } = await supabase.auth.mfa.verify({
      factorId,
      challengeId: challenge.id,
      code: normalized,
    });
    if (verifyError) {
      setFormError(
        mfaConnectionAwareMessage(verifyError, mfaVerifyErrorMessage()),
      );
      setCode("");
      setPending(false);
      return;
    }

    const next = safeRedirectPath(
      new URLSearchParams(window.location.search).get("next"),
    );
    // Full navigation so the proxy and server layouts see the new aal2
    // session cookies; client router.refresh/push can leave this page hung.
    // Keep pending true while navigating.
    window.location.assign(next);
  }

  return (
    <AuthShell title="Authenticator code">
      <form className="flex flex-col gap-3" onSubmit={onSubmit} noValidate>
        <p className="text-[13px] text-muted-foreground">
          Enter the 6-digit code from your authenticator app.
        </p>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="totp-code">Authenticator code</Label>
          <Input
            id="totp-code"
            type="text"
            inputMode="numeric"
            autoComplete="one-time-code"
            value={code}
            aria-invalid={codeError ? true : undefined}
            onChange={(event) => setCode(event.target.value)}
          />
          {codeError ? (
            <p className="text-[12px] text-short">{codeError}</p>
          ) : null}
        </div>
        {otherLabel ? (
          <button
            type="button"
            className="self-start text-[13px] text-accent"
            onClick={switchAuthenticator}
          >
            Use {otherLabel} instead
          </button>
        ) : null}
        {formError ? (
          <p className="text-[13px] text-short">{formError}</p>
        ) : null}
        <Button type="submit" className="w-full" disabled={pending}>
          {pending ? "Checking..." : "Continue"}
        </Button>
      </form>
      <div className="mt-3">
        <LogoutButton />
      </div>
    </AuthShell>
  );
}
