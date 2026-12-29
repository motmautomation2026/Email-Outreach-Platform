"use client";

import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { Download } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { useToast } from "@/components/ui/toast";
import { exportCampaignActivity, type CampaignActivityFilters } from "@/lib/analytics-api";
import { errorMessage } from "@/lib/errors";
import { saveFile } from "@/lib/save-file";
import type { ActivityExportFormat } from "@/types/analytics";

const FORMATS: { value: ActivityExportFormat; title: string; text: string }[] = [
  {
    value: "per_step",
    title: "One row per lead per step",
    text: "Every sent email with its status, times, opens, replies and bounces.",
  },
  {
    value: "per_lead",
    title: "One row per lead",
    text: "A summary: the status of each sent step side by side.",
  },
];

export function ExportActivityButton({
  workspaceId,
  campaignId,
  filters,
  filtered,
  nothingToExport,
  disabled,
}: {
  workspaceId: string | null;
  campaignId: string;
  filters: CampaignActivityFilters;
  filtered: boolean;
  nothingToExport: string | null; // why
  disabled: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [format, setFormat] = useState<ActivityExportFormat>("per_step");
  const { toast } = useToast();
  const exporting = useMutation({
    mutationFn: () =>
      workspaceId
        ? exportCampaignActivity(workspaceId, campaignId, format, filters)
        : Promise.reject(new Error("No active workspace")),
    onSuccess: ({ blob, filename }) => {
      saveFile(blob, filename ?? "Campaign activity.csv");
      setOpen(false);
    },
    onError: (error) => toast(errorMessage(error, "Could not export the activity."), "error"),
  });

  return (
    <>
      {/* The title is on the wrapper: a disabled button gets no pointer events. */}
      <span title={nothingToExport ?? undefined}>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => setOpen(true)}
          disabled={disabled || nothingToExport !== null}
          loading={exporting.isPending}
        >
          {exporting.isPending ? null : <Download className="h-4 w-4" aria-hidden="true" />}
          Export CSV
        </Button>
      </span>
      <Dialog
        open={open}
        onRequestClose={() => setOpen(false)}
        title="Export activity"
        align="center"
        className="max-w-md"
        footer={
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setOpen(false)}>
              Cancel
            </Button>
            <Button
              type="button"
              onClick={() => exporting.mutate()}
              loading={exporting.isPending}
            >
              Download CSV
            </Button>
          </div>
        }
      >
        <div className="space-y-4 p-4 text-sm text-slate-600">
          <p>
            {filtered
              ? "Only sent emails that match the current filters."
              : "All sent emails of this campaign."}
          </p>
          <fieldset className="space-y-2">
            <legend className="sr-only">Format</legend>
            {FORMATS.map((option) => (
              <label
                key={option.value}
                className={`flex cursor-pointer items-start gap-3 rounded-md border p-3 ${
                  format === option.value
                    ? "border-brand-500 bg-brand-50"
                    : "border-slate-200 bg-white"
                }`}
              >
                <input
                  type="radio"
                  name="export_format"
                  value={option.value}
                  checked={format === option.value}
                  onChange={() => setFormat(option.value)}
                  className="mt-1"
                />
                <span>
                  <span className="block font-medium text-slate-900">{option.title}</span>
                  <span className="mt-0.5 block">{option.text}</span>
                </span>
              </label>
            ))}
          </fieldset>
          <p className="text-xs text-slate-500">
            Opens are approximate. Times are in the campaign&apos;s timezone.
          </p>
        </div>
      </Dialog>
    </>
  );
}
