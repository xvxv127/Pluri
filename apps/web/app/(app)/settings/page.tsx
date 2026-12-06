import { Suspense } from "react";
import { PageFrame } from "@/components/shell/page-frame";
import { getUserEmail } from "@/lib/auth/user-email";

export default function SettingsPage() {
  return (
    <PageFrame title="Settings" panelTitle="Account">
      <Suspense fallback={<p className="font-mono text-foreground">—</p>}>
        <AccountEmail />
      </Suspense>
    </PageFrame>
  );
}

async function AccountEmail() {
  const email = await getUserEmail();
  return <p className="font-mono text-foreground">{email ?? "—"}</p>;
}
