import { ApiError, apiRequest } from "@/lib/api-client";
import { errorMessage } from "@/lib/errors";

// Campaign → Google Sheets sync (docs/adr/0024-campaign-google-sheets-sync.md).

export type SheetSyncStatus = "ACTIVE" | "PAUSED" | "NEEDS_MAPPING" | "ERROR" | "STOPPED";

/** A sheet column's target: a catalogue field id, "custom:<key>", "team" or null (skip). */
export type ColumnMapping = Record<string, string | null>;

export type SheetSyncConfig = {
  id: string;
  campaign_id: string;
  spreadsheet_id: string;
  tab_name: string;
  column_mapping: ColumnMapping;
  campaign_column_header: string;
  status: SheetSyncStatus;
  last_synced_at: string | null;
  next_sync_at: string | null;
  last_error_code: string | null;
  last_error_message: string | null;
  last_row_count: number;
  syncing: boolean;
  version: number;
};

export type SheetSyncState = {
  configured: boolean;
  service_account_email: string | null;
  sync: SheetSyncConfig | null;
  recent_runs: {
    started_at: string;
    finished_at: string;
    rows_added: number;
    rows_updated: number;
    error_code: string | null;
  }[];
  field_catalogue: { id: string; header: string }[];
  team_owned_defaults: string[];
};

export type SheetSyncPreview = {
  spreadsheet_id: string;
  tab_name: string;
  headers: { header: string; column: string; suggestion: string | null }[];
  suggested_mapping: ColumnMapping;
  unmapped: string[];
  email_column_found: boolean;
  campaign_column_header: string;
  campaign_column_exists: boolean;
};

export const TEAM = "team";
export const DEFAULT_TAB = "Email_Data";
/** Campaign statuses that may set up or restart a sync (ADR-0024 D4, amended). */
export const SHEET_SYNC_CAMPAIGN_STATUSES = new Set(["RUNNING", "PAUSED", "COMPLETED"]);

export function sheetSyncQueryKey(workspaceId: string | null | undefined, campaignId: string) {
  return ["workspace", workspaceId, "campaigns", campaignId, "sheet-sync"] as const;
}

function basePath(workspaceId: string, campaignId: string) {
  return `/api/v1/workspaces/${workspaceId}/campaigns/${campaignId}/sheet-sync`;
}

const SHEET_URL = /\/spreadsheets\/d\/([A-Za-z0-9_-]+)/;
const SHEET_ID = /^[A-Za-z0-9_-]{20,128}$/;

/** A full Sheets URL or a bare ID → the ID, or null. Mirrors the backend parser. */
export function parseSpreadsheetId(value: string): string | null {
  const trimmed = value.trim();
  const candidate = trimmed.match(SHEET_URL)?.[1] ?? trimmed;
  return SHEET_ID.test(candidate) ? candidate : null;
}

/** The person-facing sentence for a sheet sync failure. */
export function sheetSyncErrorText(
  code: string | null | undefined,
  serverMessage: string | null | undefined,
  serviceAccountEmail: string | null | undefined,
  tabName?: string,
): string {
  switch (code) {
    case "sheet_not_shared":
      return serviceAccountEmail
        ? `Share the sheet with ${serviceAccountEmail} as Editor.`
        : "Share the sheet with Outly's service account as Editor.";
    case "tab_missing":
      return tabName
        ? `We couldn't find a tab named "${tabName}" in this sheet.`
        : "We couldn't find that tab in the sheet.";
    case "sheet_not_found":
      return "We couldn't find that sheet. Check the link, or whether it was deleted.";
    case "sheets_not_configured":
      return "Google Sheets sync isn't set up yet. Contact your admin.";
    case "invalid_spreadsheet":
      return "Paste a Google Sheets link or spreadsheet ID.";
    default:
      return serverMessage || "Something went wrong with the sheet sync.";
  }
}

export function sheetSyncRequestError(
  error: unknown,
  serviceAccountEmail: string | null | undefined,
  tabName?: string,
): string {
  if (error instanceof ApiError && error.code) {
    return sheetSyncErrorText(error.code, errorMessage(error), serviceAccountEmail, tabName);
  }
  return errorMessage(error);
}

export async function getSheetSync(workspaceId: string, campaignId: string) {
  return (await apiRequest<SheetSyncState>(basePath(workspaceId, campaignId))).data;
}

export async function listSheetSyncCustomFields(workspaceId: string, campaignId: string) {
  return (await apiRequest<string[]>(`${basePath(workspaceId, campaignId)}/custom-fields`)).data;
}

export async function previewSheetSync(
  workspaceId: string,
  campaignId: string,
  payload: { spreadsheet: string; tab_name: string },
) {
  return (
    await apiRequest<SheetSyncPreview>(`${basePath(workspaceId, campaignId)}/preview`, {
      method: "POST",
      body: JSON.stringify(payload),
    })
  ).data;
}

/** Save the mapping and (re)start the sync. Also used for Resume: the server re-validates. */
export async function saveSheetSync(
  workspaceId: string,
  campaignId: string,
  payload: { spreadsheet: string; tab_name: string; column_mapping: ColumnMapping },
) {
  return (
    await apiRequest<SheetSyncState>(basePath(workspaceId, campaignId), {
      method: "PUT",
      body: JSON.stringify(payload),
    })
  ).data;
}

export async function syncSheetNow(workspaceId: string, campaignId: string) {
  return (
    await apiRequest<SheetSyncState>(`${basePath(workspaceId, campaignId)}/sync-now`, {
      method: "POST",
    })
  ).data;
}

export async function stopSheetSync(workspaceId: string, campaignId: string) {
  return (
    await apiRequest<SheetSyncState>(`${basePath(workspaceId, campaignId)}/stop`, {
      method: "POST",
    })
  ).data;
}
