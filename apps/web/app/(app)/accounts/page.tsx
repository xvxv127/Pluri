import { ConnectAccountForm } from "@/components/accounts/connect-account-form";
import { PageFrame } from "@/components/shell/page-frame";
import { Button } from "@/components/ui/button";

export default function AccountsPage() {
  const connectEnabled =
    process.env.NEXT_PUBLIC_CONNECT_FORM_ENABLED === "true";

  return (
    <PageFrame title="Accounts" panelTitle="Exchange accounts">
      <p>No exchange accounts connected yet.</p>
      {connectEnabled ? (
        <ConnectAccountForm />
      ) : (
        <Button disabled>Connect account (coming soon)</Button>
      )}
    </PageFrame>
  );
}
