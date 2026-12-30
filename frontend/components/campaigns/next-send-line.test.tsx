import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { NextSendLine } from "@/components/campaigns/next-send-line";
import { formatDate, formatDateTime } from "@/lib/format";

it("says when the next email goes out and why not sooner", () => {
  const at = "2026-12-30T09:00:00Z";
  const { container } = render(
    <NextSendLine campaignId="c-1" nextSend={{ reason: "OUTSIDE_WINDOW", at }} />,
  );
  expect(container).toHaveTextContent(
    `Next send at ${formatDateTime(at)} because it is outside the campaign's sending hours now.`,
  );
});

it("shows the plan: emails per day and about when it finishes", () => {
  const at = "2026-12-30T09:00:00Z";
  const finishes_at = "2026-12-31T06:00:00Z";
  const { container } = render(
    <NextSendLine
      campaignId="c-1"
      nextSend={{ reason: "PLANNED", at, per_day: 100, finishes_at }}
    />,
  );
  expect(container).toHaveTextContent(
    `Next send at ${formatDateTime(at)} because emails are spread out over the day and ` +
      `follow-ups wait their delay. Up to 100 per day, finishes around ${formatDate(finishes_at)}.`,
  );
});

it("points to the senders when no mailbox can send", () => {
  render(<NextSendLine campaignId="c-1" nextSend={{ reason: "MAILBOX_UNAVAILABLE", at: null }} />);
  expect(screen.getByRole("link", { name: "Check the senders" })).toHaveAttribute(
    "href",
    "/app/campaigns/c-1/senders",
  );
});
