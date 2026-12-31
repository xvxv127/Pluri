import { AccountsPanel } from "@/components/accounts/accounts-panel";
import { PageFrame } from "@/components/shell/page-frame";
import { Button } from "@/components/ui/button";

export default function AccountsPage() {
  const connectEnabled =
    process.env.NEXT_PUBLIC_CONNECT_FORM_ENABLED === "true";

  return (
    <PageFrame title="Accounts" panelTitle="Exchange accounts">
      {connectEnabled ? (
        <AccountsPanel />
      ) : (
        <>
          <p>No exchange accounts connected yet.</p>
          <Button disabled>Connect account (coming soon)</Button>
        </>
      )}
    </PageFrame>
  );
}
