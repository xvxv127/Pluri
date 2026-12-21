import { createServerClient } from "@supabase/ssr";
import { NextResponse, type NextRequest } from "next/server";
import {
  decideGate,
  isMfaPath,
  isProtectedPath,
} from "@/lib/auth/mfa-gate";
import { safeRedirectPath } from "@/lib/auth/safe-redirect";

export async function updateSession(request: NextRequest) {
  let supabaseResponse = NextResponse.next({
    request,
  });

  // With Fluid compute, don't put this client in a global environment
  // variable. Always create a new one on each request.
  const supabase = createServerClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY!,
    {
      cookies: {
        getAll() {
          return request.cookies.getAll();
        },
        setAll(cookiesToSet, headers) {
          cookiesToSet.forEach(({ name, value }) =>
            request.cookies.set(name, value),
          );
          supabaseResponse = NextResponse.next({
            request,
          });
          cookiesToSet.forEach(({ name, value, options }) =>
            supabaseResponse.cookies.set(name, value, options),
          );
          Object.entries(headers).forEach(([key, value]) =>
            supabaseResponse.headers.set(key, value),
          );
        },
      },
    },
  );

  // Do not run code between createServerClient and
  // supabase.auth.getClaims(). A simple mistake could make it very hard to debug
  // issues with users being randomly logged out.

  // IMPORTANT: If you remove getClaims() and you use server-side rendering
  // with the Supabase client, your users may be randomly logged out.
  const { data } = await supabase.auth.getClaims();
  const signedIn = Boolean(data?.claims);
  const { pathname } = request.nextUrl;
  const requiresSignIn = isProtectedPath(pathname) || isMfaPath(pathname);

  if (signedIn && (pathname === "/login" || pathname === "/signup")) {
    return redirectWithSession(request, supabaseResponse, "/dashboard");
  }

  if (!signedIn && requiresSignIn) {
    const url = request.nextUrl.clone();
    url.pathname = "/login";
    url.search = "";
    url.searchParams.set("next", safeRedirectPath(pathname));
    return finishRedirect(supabaseResponse, url);
  }

  if (signedIn && requiresSignIn) {
    const { data: aalData, error: aalError } =
      await supabase.auth.mfa.getAuthenticatorAssuranceLevel();
    const currentLevel = aalError ? null : (aalData?.currentLevel ?? null);
    const nextLevel = aalError ? null : (aalData?.nextLevel ?? null);
    const decision = decideGate({
      signedIn,
      pathname,
      currentLevel,
      nextLevel,
    });

    if (decision.action === "redirect") {
      const url = request.nextUrl.clone();
      url.pathname = decision.to;
      url.search = "";
      if (decision.to === "/mfa/enroll" || decision.to === "/mfa/verify") {
        url.searchParams.set(
          "next",
          mfaNextPath(request, pathname),
        );
      }
      return finishRedirect(supabaseResponse, url);
    }
  }

  // IMPORTANT: You *must* return the supabaseResponse object as it is. If you're
  // creating a new response object with NextResponse.next() make sure to:
  // 1. Pass the request in it, like so:
  //    const myNewResponse = NextResponse.next({ request })
  // 2. Copy over the cookies, like so:
  //    myNewResponse.cookies.setAll(supabaseResponse.cookies.getAll())
  // 3. Change the myNewResponse object to fit your needs, but avoid changing
  //    the cookies!
  // 4. Finally:
  //    return myNewResponse
  // If this is not done, you may be causing the browser and server to go out
  // of sync and terminate the user's session prematurely.

  return supabaseResponse;
}

function mfaNextPath(request: NextRequest, pathname: string): string {
  const existing = request.nextUrl.searchParams.get("next");
  if (existing) {
    return safeRedirectPath(existing);
  }
  if (isProtectedPath(pathname)) {
    return safeRedirectPath(pathname);
  }
  return safeRedirectPath("/dashboard");
}

function redirectWithSession(
  request: NextRequest,
  supabaseResponse: NextResponse,
  pathname: string,
) {
  const url = request.nextUrl.clone();
  url.pathname = pathname;
  url.search = "";
  return finishRedirect(supabaseResponse, url);
}

function finishRedirect(supabaseResponse: NextResponse, url: URL) {
  const redirectResponse = NextResponse.redirect(url);
  for (const cookie of supabaseResponse.cookies.getAll()) {
    redirectResponse.cookies.set(cookie);
  }
  for (const header of ["cache-control", "expires", "pragma"]) {
    const value = supabaseResponse.headers.get(header);
    if (value) {
      redirectResponse.headers.set(header, value);
    }
  }
  return redirectResponse;
}
