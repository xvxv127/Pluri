import { PageFrame } from "@/components/shell/page-frame";
import { Button } from "@/components/ui/button";

export default function AccountsPage() {
  return (
    <PageFrame title="Accounts" panelTitle="Exchange accounts">
      <p>No exchange accounts connected yet.</p>
      <Button disabled>Connect account (coming soon)</Button>
    </PageFrame>
  );
}
