"use client";

import { useEffect } from "react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";

// Shown in place of the part that failed to render, so one broken page never
// becomes Next's blank "Application error" screen.
export default function ErrorBoundary({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  return (
    <div className="mx-auto max-w-2xl p-6">
      <Alert variant="error">
        <p className="font-medium">This section could not be shown.</p>
        <p className="mt-1">Try again. If it keeps happening, tell your administrator which page this is.</p>
        <Button variant="outline" size="sm" className="mt-3" onClick={reset}>
          Try again
        </Button>
      </Alert>
    </div>
  );
}
