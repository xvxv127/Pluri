// Development-only check. Remove this page before launch.

import { Suspense } from "react";
import { createClient } from "@/lib/supabase/server";

export default function SupabaseCheckPage() {
  return (
    <main className="flex min-h-full flex-1 flex-col items-center justify-center gap-3 bg-background px-6 text-center">
      <h1 className="text-[16px] font-medium text-foreground">Supabase</h1>
      <Suspense
        fallback={
          <p className="text-[13px] text-muted-foreground">Checking Supabase...</p>
        }
      >
        <SupabaseStatus />
      </Suspense>
    </main>
  );
}

async function SupabaseStatus() {
  const projectUrl = process.env.NEXT_PUBLIC_SUPABASE_URL ?? "";
  let host = "";

  try {
    host = projectUrl ? new URL(projectUrl).host : "";
  } catch {
    host = "";
  }

  let status = "Supabase reachable: yes";

  try {
    const supabase = await createClient();
    const { error } = await supabase.auth.getSession();

    if (error) {
      status = error.message;
    } else if (projectUrl) {
      // getSession reads the cookie and does not contact Supabase when nobody
      // is signed in. This confirms the project answers without showing a key.
      const health = await fetch(new URL("/auth/v1/health", projectUrl), {
        cache: "no-store",
        headers: {
          apikey: process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY ?? "",
        },
      });

      if (!health.ok) {
        status = `Supabase auth health returned ${health.status}`;
      }
    } else {
      status = "Supabase URL is missing";
    }
  } catch (error) {
    status = error instanceof Error ? error.message : "Unknown error";
  }

  return (
    <>
      <p className="text-[13px] text-foreground">{status}</p>
      <p className="font-mono text-[13px] text-muted-foreground">{host}</p>
    </>
  );
}
