import { NextResponse, type NextRequest } from "next/server";

import { safeNextPath } from "@/lib/safe-next";
import { createClient } from "@/lib/supabase/server";

/**
 * Exchanges a Supabase auth code (signup confirmation, magic link, or
 * password recovery) for a session, then redirects to an approved local
 * destination only: `next` must pass the shared safeNextPath check, so this
 * never becomes an open redirect.
 *
 * The Location is relative on purpose: behind the proxy `request.url` is the
 * container's own address (https://0.0.0.0:3000), which no browser can open.
 */

function redirectTo(path: string) {
  return new NextResponse(null, { status: 307, headers: { Location: path } });
}

export async function GET(request: NextRequest) {
  const { searchParams } = new URL(request.url);
  const code = searchParams.get("code");
  const next = safeNextPath(searchParams.get("next"));

  if (code) {
    const supabase = await createClient();
    const { error } = await supabase.auth.exchangeCodeForSession(code);
    if (!error) {
      return redirectTo(next);
    }
  }

  return redirectTo("/auth/login?error=auth_callback_failed");
}
