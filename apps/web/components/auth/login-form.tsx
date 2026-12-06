"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, useSyncExternalStore } from "react";
import { createClient } from "@/lib/supabase/client";
import { loginErrorMessage } from "@/lib/auth/messages";
import { safeRedirectPath } from "@/lib/auth/safe-redirect";
import { validateEmail, validatePassword } from "@/lib/auth/validation";
import { AuthShell } from "@/components/auth/auth-shell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

function subscribe() {
  return () => {};
}

function linkErrorFromLocation() {
  return new URLSearchParams(window.location.search).get("error") === "link";
}

export function LoginForm() {
  const router = useRouter();
  const linkError = useSyncExternalStore(
    subscribe,
    linkErrorFromLocation,
    () => false,
  );
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [emailError, setEmailError] = useState<string | null>(null);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const nextEmailError = validateEmail(email);
    const nextPasswordError = validatePassword(password);
    setEmailError(nextEmailError);
    setPasswordError(nextPasswordError);
    setFormError(null);
    if (nextEmailError || nextPasswordError) {
      return;
    }

    setPending(true);
    const supabase = createClient();
    const { error } = await supabase.auth.signInWithPassword({
      email: email.trim(),
      password,
    });

    if (error) {
      setFormError(loginErrorMessage(error));
      setPending(false);
      return;
    }

    const next = safeRedirectPath(
      new URLSearchParams(window.location.search).get("next"),
    );
    router.push(next);
    router.refresh();
  }

  return (
    <AuthShell title="Log in">
      <form className="flex flex-col gap-3" onSubmit={onSubmit} noValidate>
        <Field
          id="email"
          label="Email"
          type="email"
          autoComplete="email"
          value={email}
          error={emailError}
          onChange={setEmail}
        />
        <Field
          id="password"
          label="Password"
          type="password"
          autoComplete="current-password"
          value={password}
          error={passwordError}
          onChange={setPassword}
        />
        {formError ? <FormMessage>{formError}</FormMessage> : null}
        {!formError && linkError ? (
          <FormMessage>
            That email link is invalid or expired. Request a new one.
          </FormMessage>
        ) : null}
        <Button type="submit" className="w-full" disabled={pending}>
          {pending ? "Signing in..." : "Log in"}
        </Button>
        <p className="text-[13px] text-muted-foreground">
          <Link href="/forgot-password" className="text-accent">
            Forgot password
          </Link>
        </p>
        <p className="text-[13px] text-muted-foreground">
          No account?{" "}
          <Link href="/signup" className="text-accent">
            Sign up
          </Link>
        </p>
      </form>
    </AuthShell>
  );
}

function Field({
  id,
  label,
  type,
  autoComplete,
  value,
  error,
  onChange,
}: {
  id: string;
  label: string;
  type: string;
  autoComplete: string;
  value: string;
  error: string | null;
  onChange: (value: string) => void;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type={type}
        autoComplete={autoComplete}
        value={value}
        aria-invalid={error ? true : undefined}
        onChange={(event) => onChange(event.target.value)}
      />
      {error ? <p className="text-[12px] text-short">{error}</p> : null}
    </div>
  );
}

function FormMessage({ children }: { children: string }) {
  return <p className="text-[13px] text-short">{children}</p>;
}
