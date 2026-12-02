"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Bell, Loader2 } from "lucide-react";
import { z } from "zod";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { ApiError } from "@/lib/api-client";
import { createClient } from "@/lib/supabase/client";
import { useWorkspace } from "@/lib/workspace-context";
import { getMe, updateMe } from "@/lib/workspaces-api";

const nameSchema = z.object({
  display_name: z
    .string()
    .trim()
    .min(1, "Display name is required")
    .max(100, "Display name must be at most 100 characters"),
});

// Same minimum as signup and reset-password.
const passwordSchema = z
  .object({
    password: z.string().min(8, "Password must be at least 8 characters"),
    confirm: z.string(),
  })
  .refine((v) => v.password === v.confirm, {
    message: "Passwords do not match",
    path: ["confirm"],
  });

type NameValues = z.infer<typeof nameSchema>;
type PasswordValues = z.infer<typeof passwordSchema>;
type Status = { kind: "success" | "error"; text: string } | null;

const cardClasses = "space-y-5 rounded-xl border border-slate-200 bg-white p-6 shadow-card";
const headingClasses = "border-b border-slate-100 pb-3 text-base font-semibold text-slate-900";

export default function ProfileSettingsPage() {
  const queryClient = useQueryClient();
  const { activeWorkspace } = useWorkspace();
  const { data: profile, isLoading, isError } = useQuery({ queryKey: ["me"], queryFn: getMe });

  const [nameStatus, setNameStatus] = useState<Status>(null);
  const nameForm = useForm<NameValues>({
    resolver: zodResolver(nameSchema),
    values: profile ? { display_name: profile.display_name ?? "" } : undefined,
  });
  const saveName = useMutation({
    mutationFn: (name: string) => updateMe(name),
    onSuccess: (data) => {
      queryClient.setQueryData(["me"], data);
      setNameStatus({ kind: "success", text: "Display name saved." });
    },
    onError: (err) =>
      setNameStatus({
        kind: "error",
        text: err instanceof ApiError ? err.message : "Could not save your display name.",
      }),
  });

  const [passwordStatus, setPasswordStatus] = useState<Status>(null);
  const [awaitingCode, setAwaitingCode] = useState(false);
  const [code, setCode] = useState("");
  const [submittingCode, setSubmittingCode] = useState(false);
  // Held only in memory between "send code" and "confirm code"; never sent to our API.
  const pendingPassword = useRef<string | null>(null);
  const passwordForm = useForm<PasswordValues>({
    resolver: zodResolver(passwordSchema),
    defaultValues: { password: "", confirm: "" },
  });

  async function changePassword(password: string, nonce?: string) {
    const supabase = createClient();
    const { error } = await supabase.auth.updateUser(nonce ? { password, nonce } : { password });
    if (!error) {
      pendingPassword.current = null;
      setAwaitingCode(false);
      setCode("");
      passwordForm.reset();
      setPasswordStatus({ kind: "success", text: "Password updated." });
      return;
    }
    // "Secure password change" is on and the session is older than 24 h: Supabase
    // emails a one-time code that must accompany the update.
    if (error.code === "reauthentication_needed") {
      pendingPassword.current = password;
      const { error: sendError } = await supabase.auth.reauthenticate();
      if (sendError) {
        setPasswordStatus({ kind: "error", text: "Could not send a verification code. Try again." });
        return;
      }
      setAwaitingCode(true);
      setPasswordStatus({
        kind: "success",
        text: "For your security we emailed you a verification code. Enter it below.",
      });
      return;
    }
    setPasswordStatus({ kind: "error", text: error.message || "Could not change your password." });
  }

  async function confirmCode(event: React.FormEvent) {
    event.preventDefault();
    if (!pendingPassword.current || !code.trim()) return;
    setSubmittingCode(true);
    try {
      await changePassword(pendingPassword.current, code.trim());
    } finally {
      setSubmittingCode(false);
    }
  }

  if (isLoading) {
    return (
      <div className="flex items-center justify-center gap-2 p-16 text-sm text-slate-500">
        <Loader2 className="h-5 w-5 animate-spin text-brand-600" aria-hidden="true" />
        Loading profile&hellip;
      </div>
    );
  }

  if (isError || !profile) {
    return (
      <div className="max-w-2xl">
        <Alert variant="error">Failed to load your profile. Please try again.</Alert>
      </div>
    );
  }

  const nameErrors = nameForm.formState.errors;
  const passwordErrors = passwordForm.formState.errors;
  const passwordSubmitting = passwordForm.formState.isSubmitting;

  return (
    <main className="max-w-2xl space-y-6 pb-16">
      <div>
        <p className="text-xs font-semibold uppercase tracking-[0.08em] text-brand-600">
          Account Preferences
        </p>
        <h1 className="mt-1 text-[26px] font-bold leading-8 tracking-tight text-slate-900">
          Profile
        </h1>
        <p className="mt-1 text-sm text-slate-600">Your personal details and sign-in password.</p>
      </div>

      <section className={cardClasses}>
        <h2 className={headingClasses}>Personal details</h2>
        {nameStatus ? <Alert variant={nameStatus.kind}>{nameStatus.text}</Alert> : null}
        <form
          className="space-y-4"
          noValidate
          onSubmit={nameForm.handleSubmit((values) => {
            setNameStatus(null);
            saveName.mutate(values.display_name);
          })}
        >
          <Field id="display_name" label="Display name" error={nameErrors.display_name?.message}>
            <Input autoComplete="name" maxLength={100} {...nameForm.register("display_name")} />
          </Field>
          <Field id="email" label="Email">
            <Input type="email" value={profile.email ?? ""} readOnly />
          </Field>
          <div className="space-y-1.5">
            <p className="text-sm font-medium text-slate-700">Role in {activeWorkspace?.workspace_name ?? "this workspace"}</p>
            <p className="text-sm text-slate-900">{activeWorkspace?.role_code ?? "—"}</p>
          </div>
          <div className="flex justify-end">
            <Button type="submit" disabled={saveName.isPending}>
              {saveName.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
              Save name
            </Button>
          </div>
        </form>
      </section>

      <section className={cardClasses}>
        <h2 className={headingClasses}>Password</h2>
        {passwordStatus ? (
          <Alert variant={passwordStatus.kind}>{passwordStatus.text}</Alert>
        ) : null}
        {awaitingCode ? (
          <form className="space-y-4" noValidate onSubmit={confirmCode}>
            <Field id="reauth_code" label="Verification code">
              <Input
                inputMode="numeric"
                autoComplete="one-time-code"
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
            </Field>
            <div className="flex justify-end">
              <Button type="submit" disabled={submittingCode || !code.trim()}>
                {submittingCode ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
                Confirm code
              </Button>
            </div>
          </form>
        ) : (
          <form
            className="space-y-4"
            noValidate
            onSubmit={passwordForm.handleSubmit(async (values) => {
              setPasswordStatus(null);
              await changePassword(values.password);
            })}
          >
            <Field id="new_password" label="New password" error={passwordErrors.password?.message}>
              <Input
                type="password"
                autoComplete="new-password"
                disabled={passwordSubmitting}
                {...passwordForm.register("password")}
              />
            </Field>
            <Field
              id="confirm_password"
              label="Confirm new password"
              error={passwordErrors.confirm?.message}
            >
              <Input
                type="password"
                autoComplete="new-password"
                disabled={passwordSubmitting}
                {...passwordForm.register("confirm")}
              />
            </Field>
            <div className="flex justify-end">
              <Button type="submit" disabled={passwordSubmitting}>
                {passwordSubmitting ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
                Change password
              </Button>
            </div>
          </form>
        )}
      </section>

      <Link
        href="/app/settings/notifications"
        className="inline-flex items-center gap-2 text-sm font-semibold text-brand-700 hover:underline"
      >
        <Bell className="h-4 w-4" aria-hidden="true" />
        Notification settings
      </Link>
    </main>
  );
}
