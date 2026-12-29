import { Suspense } from "react";
import Link from "next/link";
import { PageFrame } from "@/components/shell/page-frame";
import { buttonVariants } from "@/components/ui/button";
import { getUserEmail } from "@/lib/auth/user-email";

export default function SettingsPage() {
  return (
    <PageFrame title="Settings" panelTitle="Account">
      <Suspense fallback={<p className="font-mono text-foreground">—</p>}>
        <AccountEmail />
      </Suspense>
      <Link
        href="/settings/security"
        className={buttonVariants({ variant: "secondary" })}
      >
        Security
      </Link>
    </PageFrame>
  );
}

async function AccountEmail() {
  const email = await getUserEmail();
  return <p className="font-mono text-foreground">{email ?? "—"}</p>;
}
