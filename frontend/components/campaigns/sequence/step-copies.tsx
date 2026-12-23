"use client";

import { useQuery } from "@tanstack/react-query";

import { CcBccFields, type Copies } from "@/components/campaigns/sequence/cc-bcc-fields";
import { ApiError } from "@/lib/api-client";
import { previewStepCopies } from "@/lib/campaigns-api";
import type { CcMode } from "@/types/domain";

export type StepCopiesDraft = Copies & { mode: CcMode };

const MODE_LABELS: Record<CcMode, string> = {
  INHERIT: "Campaign CC/BCC",
  REPLACE: "This email's own CC/BCC",
  NONE: "No one",
};

// Why an entry is not copied for this lead (ADR-0027 D3/D4 drop reasons).
const DROP_LABELS: Record<string, string> = {
  empty: "is empty for this lead",
  invalid: "isn't a valid address for this lead",
  is_recipient: "is the lead",
  is_sender: "is the sending mailbox",
  duplicate: "is already copied",
};

export function StepCopies({
  workspaceId,
  campaignId,
  stepId,
  memberId,
  value,
  onChange,
  readOnly,
  enabled,
}: {
  workspaceId: string;
  campaignId: string;
  stepId: string;
  // The previewed prospect; null = sample data.
  memberId: string | null;
  value: StepCopiesDraft;
  onChange: (next: StepCopiesDraft) => void;
  readOnly: boolean;
  enabled: boolean;
}) {
  const preview = useQuery({
    queryKey: [
      "workspace",
      workspaceId,
      "campaigns",
      campaignId,
      "copies-preview",
      stepId,
      memberId,
      value.mode,
      value.cc,
      value.bcc,
    ],
    queryFn: () =>
      previewStepCopies(workspaceId, campaignId, stepId, {
        audience_member_id: memberId,
        email_cc_mode: value.mode,
        email_cc: value.cc,
        email_bcc: value.bcc,
      }),
    enabled,
    retry: false,
  });
  const result = preview.data;

  return (
    <div className="space-y-2 rounded-md border border-slate-200 bg-white p-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <label htmlFor="step-cc-mode" className="font-semibold text-slate-700">
          Copied
        </label>
        <select
          id="step-cc-mode"
          value={value.mode}
          disabled={readOnly}
          onChange={(event) => onChange({ ...value, mode: event.target.value as CcMode })}
          className="h-8 rounded-md border border-slate-200 bg-white px-2 text-sm"
        >
          {(Object.keys(MODE_LABELS) as CcMode[]).map((mode) => (
            <option key={mode} value={mode}>
              {MODE_LABELS[mode]}
            </option>
          ))}
        </select>
      </div>
      {value.mode === "REPLACE" ? (
        <CcBccFields
          idPrefix="step"
          copies={value}
          onChange={(next) => onChange({ ...value, ...next })}
          disabled={readOnly}
        />
      ) : null}
      <div aria-live="polite" className="text-xs text-slate-600">
        {preview.isError ? (
          <p className="text-red-600">
            {preview.error instanceof ApiError
              ? preview.error.message
              : "Couldn't show who is copied."}
          </p>
        ) : result ? (
          <>
            <p>
              {result.cc.length || result.bcc.length
                ? `For this lead: ${[
                    result.cc.length ? `CC ${result.cc.join(", ")}` : "",
                    result.bcc.length ? `BCC ${result.bcc.join(", ")}` : "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}`
                : "No one is copied for this lead."}
              {result.recipient_count > 1
                ? ` This email counts as ${result.recipient_count} recipients toward the mailbox limit.`
                : ""}
            </p>
            {result.dropped.length ? (
              <ul className="mt-1 list-disc pl-5 text-slate-500">
                {result.dropped.map((d) => (
                  <li key={`${d.field}:${d.entry}`}>
                    {`${d.field.toUpperCase()} ${d.entry} ${DROP_LABELS[d.reason] ?? "is left out"}`}
                  </li>
                ))}
              </ul>
            ) : null}
          </>
        ) : null}
      </div>
    </div>
  );
}
