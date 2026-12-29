"use server";

import { removeAuthenticatorWith } from "@/lib/auth/remove-authenticator";
import { createClient } from "@/lib/supabase/server";

export async function removeAuthenticator(factorId: string) {
  const supabase = await createClient();
  const nowS = Date.now() / 1000;
  return removeAuthenticatorWith(supabase, factorId, nowS);
}
