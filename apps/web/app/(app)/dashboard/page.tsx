import Link from "next/link";
import { PageFrame } from "@/components/shell/page-frame";
import { buttonVariants } from "@/components/ui/button";

export default function DashboardPage() {
  return (
    <PageFrame title="Dashboard" panelTitle="Portfolio">
      <p>Connect an exchange account to see your portfolio.</p>
      <Link
        href="/accounts"
        className={buttonVariants({ variant: "secondary" })}
      >
        Accounts
      </Link>
    </PageFrame>
  );
}
