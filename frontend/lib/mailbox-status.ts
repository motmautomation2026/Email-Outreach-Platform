import type { MailboxListItem } from "@/types/domain";

// Why a mailbox's replies are not being read, in words that say what to do
// (I-80). Shared by the Mailboxes list and the dashboard.
export function replyReadingProblem(
  mailbox: Pick<MailboxListItem, "connection_state" | "reply_sync_status">,
): string | null {
  if (mailbox.connection_state === "RECONNECT_REQUIRED") {
    return "Replies can't be read. Reconnect this mailbox.";
  }
  if (mailbox.connection_state === "CONNECTED" && mailbox.reply_sync_status === "RECONNECT_REQUIRED") {
    return "Missing permission to read email. Reconnect to grant it.";
  }
  return null;
}
