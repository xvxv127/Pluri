import { Suspense } from "react";
import { PageFrame } from "@/components/shell/page-frame";
import { SecurityPanel } from "@/components/settings/security-panel";
import { verifiedTotpChoices } from "@/lib/auth/mfa-setup";
import { createClient } from "@/lib/supabase/server";

export default function SecuritySettingsPage() {
  return (
    <PageFrame title="Security" panelTitle="Authenticators">
      <Suspense fallback={<p className="font-mono text-foreground">—</p>}>
        <SecurityList />
      </Suspense>
    </PageFrame>
  );
}

async function SecurityList() {
  const supabase = await createClient();
  const { data, error } = await supabase.auth.mfa.listFactors();
  const authenticators = !error && data ? verifiedTotpChoices(data) : [];

  if (authenticators.length === 0) {
    return <p>No authenticators found.</p>;
  }

  return <SecurityPanel authenticators={authenticators} />;
}
