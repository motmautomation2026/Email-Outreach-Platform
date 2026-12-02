"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Eraser, Loader2, Pencil, RotateCcw } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";
import { TypeToConfirmDialog } from "@/components/ui/type-to-confirm-dialog";
import { AddLeadDialog } from "@/components/leads/add-lead-dialog";
import { LeadProfileDetails } from "@/components/leads/lead-profile-fields";
import { LeadActivityTimeline } from "@/components/leads/lead-activity";
import { LeadCampaignHistory } from "@/components/leads/lead-campaign-history";
import { ApiError } from "@/lib/api-client";
import { eraseLead } from "@/lib/erasure-api";
import { archiveLead, getLead, unarchiveLead } from "@/lib/leads-api";
import { canEraseData, canManageContacts } from "@/lib/permissions";
import { useWorkspace } from "@/lib/workspace-context";
import type { LeadDetail } from "@/types/domain";

function fullName(lead: LeadDetail) {
  return [lead.first_name, lead.last_name].filter(Boolean).join(" ") || "Unnamed lead";
}

function errorMessage(error: unknown) {
  if (error instanceof ApiError) return error.message;
  return "We couldn't complete that request. Please try again.";
}

export function LeadDetailClient({ leadId }: { leadId: string }) {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { activeWorkspaceId, activeWorkspace } = useWorkspace();
  const [editOpen, setEditOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mayManage = canManageContacts(activeWorkspace?.role_code);
  const mayErase = canEraseData(activeWorkspace?.role_code);
  const [confirmErase, setConfirmErase] = useState(false);
  const [eraseError, setEraseError] = useState<string | null>(null);

  const leadQuery = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "lead", leadId],
    queryFn: () => getLead(activeWorkspaceId!, leadId),
    enabled: Boolean(activeWorkspaceId),
  });

  const archiveMutation = useMutation({
    mutationFn: () => archiveLead(activeWorkspaceId!, leadId, leadQuery.data!.version),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead", leadId],
      });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "leads"],
      });
      router.push("/app/leads");
    },
    onError: (err) => setError(errorMessage(err)),
  });

  const restoreMutation = useMutation({
    mutationFn: () => unarchiveLead(activeWorkspaceId!, leadId, leadQuery.data!.version),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead", leadId],
      });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "leads"],
      });
    },
    onError: (err) => setError(errorMessage(err)),
  });

  const eraseMutation = useMutation({
    mutationFn: (phrase: string) => eraseLead(activeWorkspaceId!, leadId, phrase),
    onSuccess: () => {
      setConfirmErase(false);
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead", leadId],
      });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "leads"],
      });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead-lists"],
      });
      router.push("/app/leads");
    },
    onError: (err) => setEraseError(errorMessage(err)),
  });

  if (leadQuery.isLoading) {
    return (
      <main className="grid min-h-80 place-items-center">
        <Loader2 className="h-5 w-5 animate-spin text-slate-400" />
      </main>
    );
  }

  if (leadQuery.error) {
    return (
      <main className="space-y-4">
        <Button asChild variant="ghost">
          <Link href="/app/leads">Back to leads</Link>
        </Button>
        <Alert>{errorMessage(leadQuery.error)}</Alert>
      </main>
    );
  }

  const lead = leadQuery.data;
  if (!lead) return null;

  return (
    <main className="space-y-6">
      <PageHeader
        title={fullName(lead)}
        description={lead.email}
        back={{ href: "/app/leads", label: "Back to leads" }}
        actions={
          <>
            {/* The API also edits archived leads; an erased one stays empty. */}
            {mayManage && !lead.erased_at ? (
              <Button type="button" variant="outline" onClick={() => setEditOpen(true)}>
                <Pencil className="h-4 w-4" aria-hidden="true" />
                Edit
              </Button>
            ) : null}
            {mayManage && lead.status === "ACTIVE" ? (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  disabled={archiveMutation.isPending}
                  onClick={() => archiveMutation.mutate()}
                >
                  <Archive className="h-4 w-4" aria-hidden="true" />
                  Archive
                </Button>
              </>
            ) : null}
            {mayManage && lead.status === "ARCHIVED" && !lead.erased_at ? (
              <Button
                type="button"
                variant="outline"
                loading={restoreMutation.isPending}
                onClick={() => restoreMutation.mutate()}
              >
                <RotateCcw className="h-4 w-4" aria-hidden="true" />
                Restore
              </Button>
            ) : null}
          </>
        }
      />

      {error ? <Alert>{error}</Alert> : null}
      {lead.erased_at ? (
        <Alert variant="info">
          This person&apos;s data was erased. Only an empty record remains, so that their
          past emails still count in campaign results.
        </Alert>
      ) : null}

      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-card">
        <h2 className="text-lg font-semibold tracking-normal text-slate-900">
          Profile
        </h2>
        <dl className="mt-4 grid gap-4 text-sm md:grid-cols-2">
          <div>
            <dt className="font-medium text-slate-500">Email</dt>
            <dd className="mt-1 text-slate-900">{lead.email}</dd>
          </div>
          <div>
            <dt className="font-medium text-slate-500">Status</dt>
            <dd className="mt-1 text-slate-900">{lead.status}</dd>
          </div>
          <div>
            <dt className="font-medium text-slate-500">Job title</dt>
            <dd className="mt-1 text-slate-900">{lead.title ?? "No title"}</dd>
          </div>
        </dl>
        <LeadProfileDetails
          lead={lead}
          groups={["Professional", "Location"]}
          emptyMessage="No additional profile details."
        />
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-card">
        <h2 className="text-lg font-semibold tracking-normal text-slate-900">
          Company
        </h2>
        <dl className="mt-4 grid gap-4 text-sm md:grid-cols-2">
          <div>
            <dt className="font-medium text-slate-500">Company</dt>
            <dd className="mt-1 text-slate-900">{lead.company ?? "No company"}</dd>
          </div>
        </dl>
        <LeadProfileDetails
          lead={lead}
          groups={["Company"]}
          emptyMessage="No additional company details."
        />
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-card">
        <h2 className="text-lg font-semibold tracking-normal text-slate-900">
          Lists
        </h2>
        {lead.lists.length === 0 ? (
          <p className="mt-3 text-sm text-slate-500">No list memberships.</p>
        ) : (
          <div className="mt-3 flex flex-wrap gap-2">
            {lead.lists.map((list) => (
              <Link
                key={list.id}
                href={`/app/leads/lists/${list.id}`}
                className="rounded-md border border-slate-200 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                {list.name}
              </Link>
            ))}
          </div>
        )}
      </section>

      {mayErase && !lead.erased_at ? (
        <section className="rounded-xl border border-red-200 bg-white p-5 shadow-card">
          <h2 className="text-lg font-semibold tracking-normal text-slate-900">
            Erase personal data
          </h2>
          <p className="mt-2 max-w-2xl text-sm text-slate-600">
            Permanently erases this person&apos;s name, contact details, email content and
            replies everywhere in the workspace, and stops any emails still planned for them.
            If they unsubscribed or bounced, their address stays on the suppression list so
            they are never emailed again. Counts in campaign results are kept.
          </p>
          <Button
            type="button"
            variant="outline"
            className="mt-4 border-red-200 text-red-600 hover:border-red-300 hover:bg-red-50 hover:text-red-700"
            onClick={() => {
              setEraseError(null);
              setConfirmErase(true);
            }}
          >
            <Eraser className="h-4 w-4" aria-hidden="true" />
            Erase data…
          </Button>
        </section>
      ) : null}

      {mayManage ? (
        <AddLeadDialog open={editOpen} onOpenChange={setEditOpen} lead={lead} />
      ) : null}

      <TypeToConfirmDialog
        open={confirmErase}
        title={`Erase ${lead.email}?`}
        description="This can't be undone. Everything personal about this person is erased in every campaign, list and conversation."
        phrase={lead.email}
        confirmLabel="Erase data"
        loading={eraseMutation.isPending}
        error={eraseError}
        onConfirm={() => eraseMutation.mutate(lead.email)}
        onCancel={() => setConfirmErase(false)}
      />

      {activeWorkspaceId ? (
        <>
          <LeadCampaignHistory workspaceId={activeWorkspaceId} leadId={lead.id} />
          <LeadActivityTimeline workspaceId={activeWorkspaceId} leadId={lead.id} />
        </>
      ) : null}
    </main>
  );
}
