import { apiRequest } from "@/lib/api-client";
import type {
  BulkActionResult,
  ErasureResult,
  LeadBulkDeleteResult,
  LeadDeleteFilter,
} from "@/types/domain";

// Permanent removal (ADR-0015). Every call is a POST whose body carries the typed
// confirmation, so a name or an email address never appears in a URL. The server
// compares it and re-checks the caller's role; this file only sends the request.

function post(workspaceId: string, path: string, confirm: string) {
  return apiRequest<ErasureResult>(`/api/v1/workspaces/${workspaceId}${path}`, {
    method: "POST",
    body: JSON.stringify({ confirm }),
  }).then((res) => res.data);
}

/** Delete a campaign that was never activated. */
export const purgeCampaign = (ws: string, id: string, confirm: string) =>
  post(ws, `/campaigns/${id}/purge`, confirm);

/** Erase the recipients' personal data from an archived, activated campaign. */
export const eraseCampaign = (ws: string, id: string, confirm: string) =>
  post(ws, `/campaigns/${id}/erase`, confirm);

/** Erase one person everywhere (an active suppression is kept). */
export const eraseLead = (ws: string, id: string, confirm: string) =>
  post(ws, `/leads/${id}/erase`, confirm);

/** The one word a bulk permanent delete asks for (the server compares it too). */
export const BULK_DELETE_PHRASE = "DELETE";

function bulkPost(workspaceId: string, path: string, ids: string[], confirm: string) {
  return apiRequest<BulkActionResult>(`/api/v1/workspaces/${workspaceId}${path}`, {
    method: "POST",
    body: JSON.stringify({ ids, confirm }),
  }).then((res) => res.data);
}

/** Delete up to 1,000 leads, chosen by id or by the Leads page filter, with the
 * single-delete rules (I-86). `dryRun` only counts them for the confirm dialog. */
export function bulkDeleteLeads(
  ws: string,
  target: { ids: string[] } | { filter: LeadDeleteFilter },
  // A real run sends the count the user confirmed; the server refuses (409
  // count_changed) if it now finds a different number.
  options: { dryRun: true } | { dryRun?: false; confirm: string; expectedCount: number },
) {
  return apiRequest<LeadBulkDeleteResult>(`/api/v1/workspaces/${ws}/leads/bulk-delete`, {
    method: "POST",
    body: JSON.stringify({
      ...target,
      dry_run: Boolean(options.dryRun),
      ...("confirm" in options
        ? { confirm: options.confirm, expected_count: options.expectedCount }
        : {}),
    }),
  }).then((res) => res.data);
}

/** Delete several ARCHIVED lists at once (up to 100). */
export const bulkPurgeLeadLists = (ws: string, ids: string[], confirm: string) =>
  bulkPost(ws, "/lead-lists/bulk-purge", ids, confirm);

export const purgeLeadList = (ws: string, id: string, confirm: string) =>
  post(ws, `/lead-lists/${id}/purge`, confirm);

export const purgeImport = (ws: string, id: string, confirm: string) =>
  post(ws, `/imports/${id}/purge`, confirm);

export const purgeMailbox = (ws: string, id: string, confirm: string) =>
  post(ws, `/mailboxes/${id}/purge`, confirm);

/** Permanently delete the workspace and everything in it. Irreversible. */
export const purgeWorkspace = (ws: string, confirm: string) =>
  post(ws, "/purge", confirm);

/** Imports have no name, so the confirmation is this word. */
export const IMPORT_CONFIRMATION = "DELETE";
