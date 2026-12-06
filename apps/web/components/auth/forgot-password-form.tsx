"use client";

import Link from "next/link";
import { useState } from "react";
import { createClient } from "@/lib/supabase/client";
import { RESET_SENT, resetErrorMessage } from "@/lib/auth/messages";
import { validateEmail } from "@/lib/auth/validation";
import { AuthShell } from "@/components/auth/auth-shell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export function ForgotPasswordForm() {
  const [email, setEmail] = useState("");
  const [emailError, setEmailError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [sent, setSent] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const nextEmailError = validateEmail(email);
    setEmailError(nextEmailError);
    setFormError(null);
    if (nextEmailError) {
      return;
    }

    setPending(true);
    const supabase = createClient();
    const { error } = await supabase.auth.resetPasswordForEmail(email.trim(), {
      redirectTo: `${window.location.origin}/auth/callback?next=/reset-password`,
    });

    if (error) {
      const message = resetErrorMessage(error);
      if (message === "sent") {
        setSent(true);
        return;
      }
      setFormError(message);
      setPending(false);
      return;
    }

    setSent(true);
  }

  if (sent) {
    return (
      <AuthShell title="Reset password">
        <p className="text-[13px] text-foreground">{RESET_SENT}</p>
        <p className="mt-3 text-[13px]">
          <Link href="/login" className="text-accent">
            Back to log in
          </Link>
        </p>
      </AuthShell>
    );
  }

  return (
    <AuthShell title="Reset password">
      <form className="flex flex-col gap-3" onSubmit={onSubmit} noValidate>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="email">Email</Label>
          <Input
            id="email"
            type="email"
            autoComplete="email"
            value={email}
            aria-invalid={emailError ? true : undefined}
            onChange={(event) => setEmail(event.target.value)}
          />
          {emailError ? (
            <p className="text-[12px] text-short">{emailError}</p>
          ) : null}
        </div>
        {formError ? <p className="text-[13px] text-short">{formError}</p> : null}
        <Button type="submit" className="w-full" disabled={pending}>
          {pending ? "Sending..." : "Send reset link"}
        </Button>
        <p className="text-[13px]">
          <Link href="/login" className="text-accent">
            Back to log in
          </Link>
        </p>
      </form>
    </AuthShell>
  );
}
