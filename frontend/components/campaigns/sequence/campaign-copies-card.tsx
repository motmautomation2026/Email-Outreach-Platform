"use client";

import * as React from "react";
import { useMutation } from "@tanstack/react-query";

import { CcBccFields, CopiesNotes, type Copies } from "@/components/campaigns/sequence/cc-bcc-fields";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { ApiError } from "@/lib/api-client";
import { updateCampaign } from "@/lib/campaigns-api";
import type { CampaignDetail } from "@/types/domain";

// Campaign-level CC/BCC (ADR-0027 D1): every email uses it unless the step has its
// own. Editable in DRAFT, and while PAUSED by whoever may edit the paused sequence.
export function CampaignCopiesCard({
  workspaceId,
  campaign,
  editable,
  recipients,
  onSaved,
}: {
  workspaceId: string;
  campaign: CampaignDetail;
  editable: boolean;
  recipients: number;
  onSaved: (next: CampaignDetail) => void;
}) {
  const { toast } = useToast();
  const saved: Copies = { cc: campaign.email_cc ?? [], bcc: campaign.email_bcc ?? [] };
  const savedStop = campaign.stop_on_participant_reply ?? true;
  const [copies, setCopies] = React.useState<Copies>(saved);
  const [stop, setStop] = React.useState(savedStop);
  const [warnings, setWarnings] = React.useState<string[]>([]);
  const [error, setError] = React.useState<string | null>(null);
  const [open, setOpen] = React.useState(saved.cc.length + saved.bcc.length > 0);

  const dirty =
    copies.cc.join("\n") !== saved.cc.join("\n") ||
    copies.bcc.join("\n") !== saved.bcc.join("\n") ||
    stop !== savedStop;

  const mutation = useMutation({
    mutationFn: () =>
      updateCampaign(workspaceId, campaign.id, {
        expected_version: campaign.version,
        email_cc: copies.cc,
        email_bcc: copies.bcc,
        stop_on_participant_reply: stop,
      }),
    onSuccess: (next) => {
      setError(null);
      setWarnings(next.cc_warnings ?? []);
      onSaved(next);
      toast(campaign.status === "PAUSED" ? "CC/BCC saved. Changes apply when you resume." : "CC/BCC saved");
    },
    onError: (err) => {
      setError(err instanceof ApiError ? err.message : "We couldn’t save CC/BCC. Please try again.");
    },
  });

  const configured = saved.cc.length + saved.bcc.length;
  if (!open) {
    return (
      <div className="flex items-center justify-between rounded-lg border border-slate-200 bg-white px-4 py-3 text-sm">
        <span className="text-slate-600">No one is copied on these emails.</span>
        {editable ? (
          <Button type="button" size="sm" variant="outline" onClick={() => setOpen(true)}>
            Add CC/BCC
          </Button>
        ) : null}
      </div>
    );
  }

  return (
    <section
      aria-labelledby="campaign-copies-title"
      className="space-y-3 rounded-lg border border-slate-200 bg-white p-4"
    >
      <div>
        <h3 id="campaign-copies-title" className="text-sm font-semibold text-slate-900">
          CC and BCC
        </h3>
        <p className="text-xs text-slate-500">
          Copied on every email unless an email sets its own. Use an address, or one variable
          such as {"{{custom.assistant_email}}"} to copy someone different for each lead.
        </p>
      </div>
      {error ? <Alert variant="error">{error}</Alert> : null}
      {warnings.length ? (
        <Alert variant="warning">
          {warnings.map((text) => (
            <p key={text}>{text}</p>
          ))}
        </Alert>
      ) : null}
      <CcBccFields idPrefix="campaign" copies={copies} onChange={setCopies} disabled={!editable} />
      <label className="flex items-start gap-2 text-sm text-slate-700">
        <input
          type="checkbox"
          checked={stop}
          disabled={!editable}
          onChange={(event) => setStop(event.target.checked)}
          className="mt-0.5"
        />
        <span>
          Stop the lead&apos;s sequence when someone on CC/BCC replies
          <span className="block text-xs text-slate-500">
            Their reply always shows in the lead&apos;s conversation.
          </span>
        </span>
      </label>
      {configured || copies.cc.length || copies.bcc.length ? (
        <CopiesNotes recipients={recipients} />
      ) : null}
      {editable ? (
        <div className="flex justify-end">
          <Button
            type="button"
            size="sm"
            disabled={!dirty}
            loading={mutation.isPending}
            onClick={() => mutation.mutate()}
          >
            Save CC/BCC
          </Button>
        </div>
      ) : null}
    </section>
  );
}
