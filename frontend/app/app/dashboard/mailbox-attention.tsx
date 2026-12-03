"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";

import { Alert } from "@/components/ui/alert";
import { listMailboxes } from "@/lib/mailboxes-api";
import { replyReadingProblem } from "@/lib/mailbox-status";
import { useWorkspace } from "@/lib/workspace-context";

// Mailboxes whose replies are not being read. Shares the Mailboxes page's
// query, so it costs nothing extra there; renders nothing when all is well.
export function MailboxAttention() {
  const { activeWorkspaceId } = useWorkspace();
  const mailboxesQuery = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "mailboxes"],
    queryFn: () =>
      activeWorkspaceId
        ? listMailboxes(activeWorkspaceId)
        : Promise.reject(new Error("No active workspace")),
    enabled: Boolean(activeWorkspaceId),
  });

  const problems = (mailboxesQuery.data ?? []).flatMap((mailbox) => {
    const problem = replyReadingProblem(mailbox);
    return problem ? [{ mailbox, problem }] : [];
  });
  if (problems.length === 0) return null;

  return (
    <Alert variant="warning">
      <p className="font-medium">
        {problems.length === 1 ? "A mailbox needs attention" : `${problems.length} mailboxes need attention`}
      </p>
      <ul className="mt-1 space-y-0.5">
        {problems.map(({ mailbox, problem }) => (
          <li key={mailbox.id}>
            <Link href={`/app/mailboxes/${mailbox.id}`} className="font-medium underline">
              {mailbox.email_address}
            </Link>
            : {problem}
          </li>
        ))}
      </ul>
    </Alert>
  );
}
