"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { removeAuthenticator } from "@/app/(app)/settings/security/actions";
import {
  mfaConnectionAwareMessage,
  mfaGenericErrorMessage,
  mfaVerifyErrorMessage,
  securityRemoveFailedMessage,
  securityStaleMessage,
} from "@/lib/auth/messages";
import { normalizeTotpCode, validateTotpCode } from "@/lib/auth/mfa-code";
import type { VerifiedTotpChoice } from "@/lib/auth/mfa-setup";
import { createClient } from "@/lib/supabase/client";

export function SecurityPanel({
  authenticators,
}: {
  authenticators: VerifiedTotpChoice[];
}) {
  const canRemove = authenticators.length >= 2;
  const [openId, setOpenId] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [codeError, setCodeError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  function openRemove(factorId: string) {
    setOpenId(factorId);
    setCode("");
    setCodeError(null);
    setFormError(null);
  }

  function closeRemove() {
    setOpenId(null);
    setCode("");
    setCodeError(null);
    setFormError(null);
    setPending(false);
  }

  async function confirmRemove(targetId: string) {
    const nextCodeError = validateTotpCode(code);
    setCodeError(nextCodeError);
    setFormError(null);
    if (nextCodeError) {
      return;
    }

    const other = authenticators.find((item) => item.id !== targetId);
    if (!other) {
      setFormError(securityRemoveFailedMessage());
      return;
    }

    setPending(true);
    const supabase = createClient();
    const normalized = normalizeTotpCode(code);

    const { data: challenge, error: challengeError } =
      await supabase.auth.mfa.challenge({ factorId: other.id });
    if (challengeError || !challenge) {
      setFormError(
        mfaConnectionAwareMessage(challengeError, mfaGenericErrorMessage()),
      );
      setPending(false);
      return;
    }

    const { error: verifyError } = await supabase.auth.mfa.verify({
      factorId: other.id,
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

    const result = await removeAuthenticator(targetId);
    if (result.status === "ok") {
      // Full navigation so the layout sees the reduced factor list.
      // eslint-disable-next-line @next/next/no-location-assign-relative-destination
      window.location.assign("/mfa/backup");
      return;
    }
    if (result.status === "mfa_required") {
      // eslint-disable-next-line @next/next/no-location-assign-relative-destination
      window.location.assign("/mfa/verify");
      return;
    }
    if (result.status === "stale") {
      setFormError(securityStaleMessage());
      setPending(false);
      return;
    }

    setFormError(securityRemoveFailedMessage());
    setPending(false);
  }

  return (
    <div className="flex w-full flex-col gap-3">
      {!canRemove ? (
        <p>You must keep at least one authenticator.</p>
      ) : null}
      <ul className="flex w-full flex-col gap-3">
        {authenticators.map((item, index) => {
          const confirming = openId === item.id;
          return (
            <li
              key={`${item.label}-${index}`}
              className="flex w-full flex-col gap-2 border-b border-border pb-3 last:border-b-0"
            >
              <div className="flex w-full items-center justify-between gap-3">
                <span className="text-foreground">{item.label}</span>
                <Button
                  variant="secondary"
                  disabled={!canRemove || pending}
                  onClick={() => openRemove(item.id)}
                >
                  Remove
                </Button>
              </div>
              {confirming ? (
                <form
                  className="flex flex-col gap-2"
                  onSubmit={(event) => {
                    event.preventDefault();
                    void confirmRemove(item.id);
                  }}
                >
                  <p>
                    Remove this authenticator? You will be asked to add a
                    replacement.
                  </p>
                  <p>
                    Enter a code from a DIFFERENT authenticator to confirm.
                  </p>
                  <div className="flex flex-col gap-1.5">
                    <Label htmlFor="remove-totp-code">Authenticator code</Label>
                    <Input
                      id="remove-totp-code"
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
                  {formError ? (
                    <p className="text-[13px] text-short">{formError}</p>
                  ) : null}
                  <div className="flex gap-2">
                    <Button type="submit" disabled={pending}>
                      {pending ? "Checking..." : "Confirm remove"}
                    </Button>
                    <Button
                      type="button"
                      variant="secondary"
                      disabled={pending}
                      onClick={closeRemove}
                    >
                      Cancel
                    </Button>
                  </div>
                </form>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
