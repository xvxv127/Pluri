"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { createClient } from "@/lib/supabase/client";
import { isRateLimited } from "@/lib/auth/messages";
import {
  validatePassword,
  validatePasswordMatch,
} from "@/lib/auth/validation";
import { AuthShell } from "@/components/auth/auth-shell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export function ResetPasswordForm() {
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const router = useRouter();
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const nextPasswordError = validatePassword(password);
    const nextConfirmError = validatePasswordMatch(password, confirmation);
    setPasswordError(nextPasswordError);
    setConfirmError(nextConfirmError);
    setFormError(null);
    if (nextPasswordError || nextConfirmError) {
      return;
    }

    setPending(true);
    const supabase = createClient();
    const { error } = await supabase.auth.updateUser({ password });

    if (error) {
      setFormError(
        isRateLimited(error)
          ? "Too many attempts. Wait a moment and try again."
          : "Could not update the password. Request a new reset link.",
      );
      setPending(false);
      return;
    }

    router.push("/dashboard");
    router.refresh();
  }

  return (
    <AuthShell title="New password">
      <form className="flex flex-col gap-3" onSubmit={onSubmit} noValidate>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="password">New password</Label>
          <Input
            id="password"
            type="password"
            autoComplete="new-password"
            value={password}
            aria-invalid={passwordError ? true : undefined}
            onChange={(event) => setPassword(event.target.value)}
          />
          {passwordError ? (
            <p className="text-[12px] text-short">{passwordError}</p>
          ) : null}
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="confirm-password">Confirm password</Label>
          <Input
            id="confirm-password"
            type="password"
            autoComplete="new-password"
            value={confirmation}
            aria-invalid={confirmError ? true : undefined}
            onChange={(event) => setConfirmation(event.target.value)}
          />
          {confirmError ? (
            <p className="text-[12px] text-short">{confirmError}</p>
          ) : null}
        </div>
        {formError ? <p className="text-[13px] text-short">{formError}</p> : null}
        <Button type="submit" className="w-full" disabled={pending}>
          {pending ? "Saving..." : "Save password"}
        </Button>
      </form>
    </AuthShell>
  );
}
