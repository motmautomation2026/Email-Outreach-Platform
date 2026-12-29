import type { Tone } from "@/components/ui/status-badge";
import type { ExistingLeads, ImportKind, ImportOutcomeCount } from "@/types/domain";

// What the preview says will happen to a lead that already exists.
const EXISTING: Record<ExistingLeads, string> = {
  fill: "only its empty fields are filled",
  overwrite: "its values are replaced by the ones in the file",
  skip: "it is kept unchanged",
};

type Outcome = { label: string; tone: Tone; detail: string; phrase: string };

const ORDER = ["READY", "ACCEPTED", "DUPLICATE", "REJECTED"];

const UPDATED_REASON = "updated_existing";

// One wording for an import row's status + reason code, shared by the preview
// and the results page. Reason codes come from the import worker; a code may
// carry detail after ":" (ignored_invalid:website,linkedin_url /
// phone_invalid_left_blank[:other,fields] / invalid_field:<message>).
export function describeOutcome(
  status: string,
  reason: string | null,
  kind: ImportKind,
  existingLeads: ExistingLeads = "fill",
): Outcome {
  const leads = kind === "LEADS";
  const [code, detail = ""] = reason ? splitOnce(reason) : [null, ""];
  // An updated row may carry its own dropped cells: updated_existing:<reason>.
  const dropped =
    code === UPDATED_REASON ? droppedValues(...splitOnce(detail)) : droppedValues(code, detail);
  if (status === "READY") {
    return {
      label: "Ready",
      tone: "brand",
      detail: leads
        ? `Will be imported. If a lead with this email already exists, ${EXISTING[existingLeads]}.` +
          (dropped ? ` Note: ${dropped}.` : "")
        : "Will be added to suppressions.",
      phrase: "ready",
    };
  }
  if (status === "ACCEPTED") {
    return {
      label: leads ? "Imported" : "Suppressed",
      tone: "success",
      detail: (leads ? "New lead created" : "Suppression added") + (dropped ? `; ${dropped}` : ""),
      phrase: leads ? "created" : "suppressed",
    };
  }
  if (status === "DUPLICATE") {
    if (code === "duplicate_in_file") {
      return {
        label: "Duplicate in file",
        tone: "neutral",
        detail: "Same email as an earlier row in this file, so it was counted once.",
        phrase: "duplicate in file",
      };
    }
    if (code === UPDATED_REASON) {
      return {
        label: "Updated",
        tone: "success",
        detail:
          "This lead already existed. Its values were updated from the file" +
          (dropped ? `; ${dropped}.` : "."),
        phrase: "updated",
      };
    }
    if (code === "already_exists") {
      return {
        label: leads ? "Already exists" : "Already suppressed",
        tone: "neutral",
        detail: leads
          ? "A lead with this email already exists. Nothing in this row changed it."
          : "This address is already suppressed.",
        phrase: leads ? "unchanged (already existed)" : "already suppressed",
      };
    }
    // Rows recorded before duplicate reasons existed.
    return {
      label: "Duplicate",
      tone: "neutral",
      detail: "This email already exists or appears earlier in the file.",
      phrase: "duplicate",
    };
  }
  if (code === "missing_email") {
    return { label: "Missing email", tone: "danger", detail: "The email cell is empty.", phrase: "missing email" };
  }
  if (code === "invalid_email") {
    return {
      label: "Invalid email",
      tone: "danger",
      detail: "This is not a valid email address.",
      phrase: "invalid email",
    };
  }
  if (code === "invalid_field") {
    return { label: "Invalid value", tone: "danger", detail: detail || "A value is not allowed.", phrase: "invalid value" };
  }
  return { label: "Rejected", tone: "danger", detail: reason ?? "Rejected.", phrase: "rejected" };
}

// Optional cells that failed validation were left blank instead of rejecting the row.
function droppedValues(code: string | null, detail: string): string {
  const notes: string[] = [];
  if (code === "phone_invalid_left_blank") notes.push("phone number not valid, left blank");
  if ((code === "phone_invalid_left_blank" || code === "ignored_invalid") && detail) {
    notes.push(`invalid values ignored: ${detail.split(",").join(", ")}`);
  }
  return notes.join("; ");
}

function splitOnce(reason: string): [string, string] {
  const at = reason.indexOf(":");
  return at === -1 ? [reason, ""] : [reason.slice(0, at), reason.slice(at + 1)];
}

// Rows that changed a lead which already existed.
export function updatedCount(summary: ImportOutcomeCount[]) {
  return summary
    .filter((item) => item.reason === UPDATED_REASON)
    .reduce((sum, item) => sum + item.count, 0);
}

function plural(count: number, word: string) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

// "3 rows: 1 created, 1 duplicate in file, 1 invalid email · 2 blank lines skipped"
export function summarizeOutcomes(
  summary: ImportOutcomeCount[],
  kind: ImportKind,
  blankLinesSkipped = 0,
) {
  const sorted = [...summary].sort(
    (a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status),
  );
  const byPhrase = new Map<string, number>();
  for (const item of sorted) {
    const { phrase } = describeOutcome(item.status, item.reason, kind);
    byPhrase.set(phrase, (byPhrase.get(phrase) ?? 0) + item.count);
  }
  const total = summary.reduce((sum, item) => sum + item.count, 0);
  const parts = [...byPhrase].map(([phrase, count]) => `${count} ${phrase}`);
  let text = `${plural(total, "row")}${parts.length ? `: ${parts.join(", ")}` : ""}`;
  if (blankLinesSkipped > 0) text += ` · ${plural(blankLinesSkipped, "blank line")} skipped`;
  return text;
}
