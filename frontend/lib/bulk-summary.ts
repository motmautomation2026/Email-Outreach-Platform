import { BULK_DELETE_PHRASE } from "@/lib/erasure-api";
import type { BulkActionResult, LeadBulkDeleteResult } from "@/types/domain";

// One sentence for a toast. A partial result names the first reason so the user
// knows why some rows were left alone instead of seeing a bare count.
export function summarizeBulk(result: BulkActionResult, verb: string): string {
  const { succeeded, failed, results } = result;
  if (failed === 0) return `${verb} ${succeeded} item${succeeded === 1 ? "" : "s"}.`;
  const firstReason = results.find((r) => !r.ok)?.message;
  const head =
    succeeded === 0
      ? `Nothing was ${verb.toLowerCase()}.`
      : `${verb} ${succeeded}, ${failed} could not be changed.`;
  return firstReason ? `${head} ${firstReason}` : head;
}

const SKIP_LABELS: Record<string, string> = {
  already_deleted: "already deleted",
  not_found: "not found",
  send_in_flight: "an email to them is being sent right now; try again shortly",
  in_use: "in use by a list being captured; try again shortly",
  busy: "the database was busy; try again",
};

/** What the user types to confirm deleting `count` leads: above 50 the count itself,
 * so a large delete is never one reflexive word (owner decision, I-86). The server
 * still checks only the fixed word, which the caller sends. */
export function leadDeletePhrase(count: number): string {
  return count > 50 ? String(count) : BULK_DELETE_PHRASE;
}

/** One sentence for a bulk lead delete (I-86), with why any were skipped. */
export function summarizeLeadDelete(result: LeadBulkDeleteResult): string {
  const head = `Deleted ${result.deleted} lead${result.deleted === 1 ? "" : "s"}.`;
  if (result.skipped === 0) return head;
  const reasons = Object.entries(result.skipped_reasons)
    .map(([code, n]) => `${n} ${SKIP_LABELS[code] ?? code}`)
    .join(", ");
  return `${head} ${result.skipped} skipped: ${reasons}.`;
}
