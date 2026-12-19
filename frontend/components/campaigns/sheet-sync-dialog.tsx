"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, CheckCircle2, Copy } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { useToast } from "@/components/ui/toast";
import {
  type ColumnMapping,
  DEFAULT_TAB,
  type SheetSyncPreview,
  type SheetSyncState,
  TEAM,
  listSheetSyncCustomFields,
  parseSpreadsheetId,
  previewSheetSync,
  saveSheetSync,
  sheetSyncQueryKey,
  sheetSyncRequestError,
} from "@/lib/sheet-sync-api";
import { useWorkspace } from "@/lib/workspace-context";

type Props = {
  open: boolean;
  onClose: () => void;
  campaignId: string;
  state: SheetSyncState | undefined;
};

const SKIP = "";

/**
 * Two steps (ADR-0024): share + check the tab, then map its columns. Saving
 * starts the sync; the server re-validates everything, so this only guides.
 */
export function SheetSyncDialog({ open, onClose, campaignId, state }: Props) {
  const { activeWorkspaceId } = useWorkspace();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const existing = state?.sync ?? null;
  const email = state?.service_account_email ?? null;

  const [sheet, setSheet] = useState(existing?.spreadsheet_id ?? "");
  const [tab, setTab] = useState(existing?.tab_name ?? DEFAULT_TAB);
  const [preview, setPreview] = useState<SheetSyncPreview | null>(null);
  const [mapping, setMapping] = useState<ColumnMapping>({});
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const customFields = useQuery({
    queryKey: [...sheetSyncQueryKey(activeWorkspaceId, campaignId), "custom-fields"],
    queryFn: () => listSheetSyncCustomFields(activeWorkspaceId as string, campaignId),
    enabled: Boolean(open && preview && activeWorkspaceId),
  });

  const checkMutation = useMutation({
    mutationFn: () =>
      previewSheetSync(activeWorkspaceId as string, campaignId, {
        spreadsheet: sheet,
        tab_name: tab.trim(),
      }),
    onSuccess: (result) => {
      setError(null);
      setPreview(result);
      // Editing keeps what was saved; new columns get the suggestion.
      const saved = existing?.tab_name === result.tab_name ? existing.column_mapping : {};
      const next: ColumnMapping = {};
      for (const { header, suggestion } of result.headers) {
        if (header === result.campaign_column_header) continue;
        next[header] = header in saved ? saved[header] : suggestion;
      }
      setMapping(next);
    },
    onError: (err) => setError(sheetSyncRequestError(err, email, tab.trim())),
  });

  const saveMutation = useMutation({
    mutationFn: () =>
      saveSheetSync(activeWorkspaceId as string, campaignId, {
        spreadsheet: preview?.spreadsheet_id ?? sheet,
        tab_name: preview?.tab_name ?? tab.trim(),
        column_mapping: mapping,
      }),
    onSuccess: (result) => {
      queryClient.setQueryData(sheetSyncQueryKey(activeWorkspaceId, campaignId), result);
      toast("Sheet sync started");
      close();
    },
    onError: (err) => setError(sheetSyncRequestError(err, email, preview?.tab_name)),
  });

  function close() {
    setPreview(null);
    setError(null);
    onClose();
  }

  async function copyEmail() {
    if (!email) return;
    await navigator.clipboard?.writeText(email);
    setCopied(true);
  }

  const notConfigured = state !== undefined && !state.configured;
  const sheetId = parseSpreadsheetId(sheet);
  const emailMapped = Object.values(mapping).includes("email");
  const fields = state?.field_catalogue ?? [];
  const fieldLabel = (id: string | null) =>
    fields.find((f) => f.id === id)?.header ?? (id?.startsWith("custom:") ? id.slice(7) : id);

  const footer = preview ? (
    <div className="flex items-center justify-between gap-2">
      <Button variant="outline" onClick={() => setPreview(null)}>
        Back
      </Button>
      <Button
        disabled={!emailMapped}
        loading={saveMutation.isPending}
        onClick={() => saveMutation.mutate()}
      >
        Start sync
      </Button>
    </div>
  ) : (
    <div className="flex justify-end gap-2">
      <Button variant="outline" onClick={close}>
        Cancel
      </Button>
      <Button
        disabled={notConfigured || !sheetId || !tab.trim()}
        loading={checkMutation.isPending}
        onClick={() => checkMutation.mutate()}
      >
        Check
      </Button>
    </div>
  );

  return (
    <Dialog
      open={open}
      onRequestClose={close}
      title="Sync to Google Sheet"
      align="center"
      className="max-w-2xl"
      footer={notConfigured ? undefined : footer}
    >
      <div className="space-y-4 p-4">
        {error && <Alert variant="error">{error}</Alert>}

        {notConfigured ? (
          <Alert variant="info">Google Sheets sync isn&apos;t set up yet. Contact your admin.</Alert>
        ) : !preview ? (
          <>
            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm">
              <p className="font-semibold text-slate-900">Step 1 · Share your sheet</p>
              <p className="mt-1 text-slate-600">
                Share your sheet with this address as <strong>Editor</strong>:
              </p>
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded bg-white px-2 py-1 text-slate-800">
                  {email}
                </code>
                <Button variant="outline" size="sm" onClick={copyEmail} aria-label="Copy email">
                  {copied ? <Check className="h-4 w-4" aria-hidden="true" /> : <Copy className="h-4 w-4" aria-hidden="true" />}
                  {copied ? "Copied" : "Copy"}
                </Button>
              </div>
            </div>
            <Field
              label="Google Sheet link or ID"
              required
              error={sheet.trim() && !sheetId ? "Paste a Google Sheets link or spreadsheet ID." : undefined}
            >
              <Input
                value={sheet}
                placeholder="https://docs.google.com/spreadsheets/d/…"
                onChange={(e) => setSheet(e.target.value)}
              />
            </Field>
            <Field label="Tab name" required>
              <Input value={tab} onChange={(e) => setTab(e.target.value)} />
            </Field>
          </>
        ) : (
          <>
            <p className="text-sm font-semibold text-slate-900">
              Step 2 · Match your columns to Outly fields
            </p>
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs uppercase text-slate-500">
                  <th className="py-1.5 pr-2 font-semibold">Sheet column</th>
                  <th className="py-1.5 font-semibold">Outly field</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(mapping).map(([header, value]) => {
                  const auto =
                    preview.suggested_mapping[header] === value && value !== null && value !== TEAM;
                  return (
                    <tr key={header} className="border-t border-slate-100">
                      <td className="py-1.5 pr-2 font-medium text-slate-800">
                        <span className="inline-flex items-center gap-1.5">
                          {auto && (
                            <CheckCircle2
                              className="h-4 w-4 text-emerald-600"
                              aria-label="Matched automatically"
                            />
                          )}
                          {header}
                        </span>
                      </td>
                      <td className="py-1.5">
                        <Select
                          aria-label={`Outly field for ${header}`}
                          value={value ?? SKIP}
                          onChange={(e) =>
                            setMapping({ ...mapping, [header]: e.target.value || null })
                          }
                        >
                          {fields.map((f) => (
                            <option key={f.id} value={f.id}>
                              {f.header}
                            </option>
                          ))}
                          {(customFields.data ?? []).map((key) => (
                            <option key={key} value={`custom:${key}`}>
                              Custom field: {key}
                            </option>
                          ))}
                          {value?.startsWith("custom:") &&
                            !customFields.data?.includes(value.slice(7)) && (
                              <option value={value}>Custom field: {fieldLabel(value)}</option>
                            )}
                          <option value={TEAM}>Team column, never written</option>
                          <option value={SKIP}>Skip</option>
                        </Select>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {!emailMapped && (
              <Alert variant="warning">Map one column to EMAIL to continue.</Alert>
            )}
            <div className="space-y-1 text-xs text-slate-500">
              <p>
                If several campaigns use this tab, Outly adds an {preview.campaign_column_header}{" "}
                column.
              </p>
              <p>
                Outly never deletes rows or overwrites your team&apos;s columns. Rows already
                copied stay in your sheet if a lead is later erased in Outly.
              </p>
            </div>
          </>
        )}
      </div>
    </Dialog>
  );
}
