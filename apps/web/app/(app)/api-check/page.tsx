import { Suspense } from "react";
import { PageFrame } from "@/components/shell/page-frame";
import {
  checkApiSession,
  type SessionCheckStatus,
} from "@/lib/api/session-check";
import { createClient } from "@/lib/supabase/server";

const SENTENCES: Record<SessionCheckStatus, string> = {
  ok: "API accepted your login (aal2).",
  not_signed_in: "You are not signed in.",
  misconfigured: "The API address is not set up.",
  unauthorized: "API refused your login.",
  mfa_required: "API says you need the second authenticator.",
  unreachable: "API could not be reached.",
  unexpected: "API returned an unexpected response.",
};

export default function ApiCheckPage() {
  return (
    <PageFrame title="API check" panelTitle="Session">
      <p>Temporary developer check, will be removed</p>
      <Suspense fallback={<p className="font-mono text-foreground">—</p>}>
        <ApiCheckResult />
      </Suspense>
    </PageFrame>
  );
}

async function ApiCheckResult() {
  const supabase = await createClient();
  const { data, error } = await supabase.auth.getSession();
  const accessToken =
    !error && typeof data.session?.access_token === "string"
      ? data.session.access_token
      : null;

  const status = await checkApiSession({
    apiBaseUrl: process.env.PLURI_API_URL ?? "",
    accessToken,
    fetch,
  });

  return <p>{SENTENCES[status]}</p>;
}
