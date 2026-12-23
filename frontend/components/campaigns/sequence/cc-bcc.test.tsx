import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const campaignsApi = vi.hoisted(() => ({
  updateCampaign: vi.fn(),
  updateSequenceStep: vi.fn(),
  listSequencePreviewRecipients: vi.fn(),
  sendSequenceStepTestEmail: vi.fn(),
  previewStepCopies: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => campaignsApi);

const templatesApi = vi.hoisted(() => ({
  previewTemplate: vi.fn(),
  listTemplates: vi.fn(),
  getTemplate: vi.fn(),
  createTemplate: vi.fn(),
}));
vi.mock("@/lib/templates-api", () => templatesApi);

import type { CampaignDetail, SequenceStep } from "@/types/domain";

import { CampaignCopiesCard } from "./campaign-copies-card";
import { CcBccFields, copyEntryProblem, type Copies } from "./cc-bcc-fields";
import { EmailStepDialog } from "./email-step-dialog";
import { TestSendControl } from "./test-send-control";

function withQuery(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

function Fields({ allowVariables = true }: { allowVariables?: boolean }) {
  const [copies, setCopies] = React.useState<Copies>({ cc: [], bcc: [] });
  return (
    <>
      <CcBccFields idPrefix="t" copies={copies} onChange={setCopies} allowVariables={allowVariables} />
      <output data-testid="value">{JSON.stringify(copies)}</output>
    </>
  );
}

describe("copyEntryProblem", () => {
  const empty = { cc: [], bcc: [] };
  it("accepts an address or exactly one variable", () => {
    expect(copyEntryProblem("boss@client.test", empty, "cc", true)).toBeNull();
    expect(copyEntryProblem("{{custom.assistant_email}}", empty, "cc", true)).toBeNull();
  });
  it("refuses composed values, bad addresses, variables in tests, repeats and a sixth", () => {
    expect(copyEntryProblem("{{first_name}}@acme.test", empty, "cc", true)).toMatch(/exactly one variable/);
    expect(copyEntryProblem("not an address", empty, "cc", true)).toMatch(/valid email/);
    expect(copyEntryProblem("{{email}}", empty, "cc", false)).toMatch(/not a variable/);
    expect(copyEntryProblem("A@x.test", { cc: ["a@x.test"], bcc: [] }, "cc", true)).toMatch(/Already added/);
    expect(copyEntryProblem("a@x.test", { cc: [], bcc: ["a@x.test"] }, "cc", true)).toMatch(/Already in BCC/);
    const five = { cc: ["a@x.t1", "b@x.t1", "c@x.t1", "d@x.t1", "e@x.t1"], bcc: [] };
    expect(copyEntryProblem("f@x.test", five, "cc", true)).toMatch(/At most 5/);
  });
});

describe("CcBccFields", () => {
  it("adds chips on Enter and removes them", async () => {
    const user = userEvent.setup();
    render(<Fields />);
    await user.type(screen.getByLabelText("CC"), "boss@client.test{Enter}");
    await user.type(screen.getByLabelText("BCC"), "audit@client.test{Enter}");
    expect(screen.getByTestId("value").textContent).toBe(
      JSON.stringify({ cc: ["boss@client.test"], bcc: ["audit@client.test"] }),
    );
    await user.click(screen.getByRole("button", { name: "Remove boss@client.test from CC" }));
    expect(screen.getByTestId("value").textContent).toBe(
      JSON.stringify({ cc: [], bcc: ["audit@client.test"] }),
    );
  });

  it("explains a refused entry and keeps the text", async () => {
    const user = userEvent.setup();
    render(<Fields allowVariables={false} />);
    await user.type(screen.getByLabelText("CC"), "{{{{email}}{Enter}");
    expect(screen.getByRole("alert")).toHaveTextContent(/not a variable/);
    expect(screen.getByTestId("value").textContent).toBe(JSON.stringify({ cc: [], bcc: [] }));
  });
});

describe("TestSendControl copies", () => {
  beforeEach(() => {
    campaignsApi.sendSequenceStepTestEmail.mockReset();
    campaignsApi.sendSequenceStepTestEmail.mockResolvedValue({
      status: "SENT",
      recipient_email: "me@example.com",
    });
  });

  function renderControl() {
    render(
      <TestSendControl
        workspaceId="ws"
        campaignId="c"
        stepId="s"
        mailboxId="mb"
        fromLabel="Sam"
        audienceMemberId={null}
        subject="Hi"
        preheader=""
        bodyHtml="<p>x</p>"
        blockedReason={null}
      />,
    );
  }

  async function fillAndOpen(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole("button", { name: /Send Test Email/ }));
    await user.type(screen.getByPlaceholderText("you@company.com"), "me@example.com");
    await user.click(screen.getByLabelText(/I confirm this address/));
  }

  it("sends no copies unless asked", async () => {
    const user = userEvent.setup();
    renderControl();
    await fillAndOpen(user);
    await user.click(screen.getByRole("button", { name: "Send test" }));
    await waitFor(() => expect(campaignsApi.sendSequenceStepTestEmail).toHaveBeenCalled());
    const payload = campaignsApi.sendSequenceStepTestEmail.mock.calls[0][3];
    expect(payload.include_cc_bcc).toBeUndefined();
    expect(payload.test_cc).toBeUndefined();
  });

  it("copies only the typed addresses when the box is ticked", async () => {
    const user = userEvent.setup();
    renderControl();
    await fillAndOpen(user);
    await user.click(screen.getByLabelText("Include CC/BCC in this test"));
    await user.type(screen.getByLabelText("CC"), "me+cc@example.com{Enter}");
    await user.type(screen.getByLabelText("BCC"), "me+bcc@example.com{Enter}");
    await user.click(screen.getByRole("button", { name: "Send test" }));
    await waitFor(() => expect(campaignsApi.sendSequenceStepTestEmail).toHaveBeenCalled());
    const payload = campaignsApi.sendSequenceStepTestEmail.mock.calls[0][3];
    expect(payload).toMatchObject({
      include_cc_bcc: true,
      test_cc: ["me+cc@example.com"],
      test_bcc: ["me+bcc@example.com"],
    });
    // The test dialog offers no variables.
    expect(screen.queryByRole("button", { name: /Insert variable in CC/ })).toBeNull();
  });
});

const step: SequenceStep = {
  id: "e1",
  sequence_id: "seq-1",
  campaign_id: "camp-1",
  position: 1,
  kind: "EMAIL",
  email_subject: "Hello",
  email_body_html: "<p>Hi</p>",
  email_preheader: null,
  email_variable_schema: {},
  wait_duration_minutes: null,
  source_template_version_id: null,
  version: 3,
  created_at: "",
  updated_at: "",
};

describe("EmailStepDialog copies", () => {
  beforeEach(() => {
    for (const fn of Object.values(campaignsApi)) fn.mockReset();
    campaignsApi.listSequencePreviewRecipients.mockResolvedValue({
      source: "NONE",
      items: [],
      total: 0,
      next_cursor: null,
    });
    templatesApi.previewTemplate.mockResolvedValue({ subject: "Hello", body_html: "<p>Hi</p>" });
    campaignsApi.previewStepCopies.mockResolvedValue({
      cc: ["boss@client.test"],
      bcc: [],
      dropped: [{ field: "cc", entry: "{{custom.cfo}}", reason: "empty" }],
      recipient_count: 2,
    });
  });

  it("saves the step's own CC and shows who is copied for the lead", async () => {
    const user = userEvent.setup();
    campaignsApi.updateSequenceStep.mockResolvedValue({
      ...step,
      version: 4,
      email_cc_mode: "REPLACE",
      email_cc: ["boss@client.test"],
      email_bcc: [],
    });
    withQuery(
      <EmailStepDialog
        open
        workspaceId="ws"
        campaignId="camp-1"
        step={step}
        stepNumber={1}
        day={1}
        previousEmailDay={null}
        precedingWait={null}
        readOnly={false}
        canTestSend={false}
        mailboxes={[]}
        onClose={() => {}}
        onSaved={() => {}}
        onRefetch={async () => ({ step: null, wait: null })}
        onLocked={() => {}}
      />,
    );
    expect(await screen.findByText(/For this lead: CC boss@client.test/)).toBeInTheDocument();
    expect(screen.getByText(/counts as 2 recipients/)).toBeInTheDocument();
    expect(screen.getByText("CC {{custom.cfo}} is empty for this lead")).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Copied"), "REPLACE");
    await user.type(screen.getByLabelText("CC"), "boss@client.test{Enter}");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
    expect(campaignsApi.updateSequenceStep.mock.calls[0][3]).toMatchObject({
      expected_version: 3,
      email_cc_mode: "REPLACE",
      email_cc: ["boss@client.test"],
      email_bcc: [],
    });
  });

  it("does not send CC fields when they were not touched", async () => {
    const user = userEvent.setup();
    campaignsApi.updateSequenceStep.mockResolvedValue({ ...step, version: 4 });
    withQuery(
      <EmailStepDialog
        open
        workspaceId="ws"
        campaignId="camp-1"
        step={step}
        stepNumber={1}
        day={1}
        previousEmailDay={null}
        precedingWait={null}
        readOnly={false}
        canTestSend={false}
        mailboxes={[]}
        onClose={() => {}}
        onSaved={() => {}}
        onRefetch={async () => ({ step: null, wait: null })}
        onLocked={() => {}}
      />,
    );
    const subject = screen.getByLabelText("Subject");
    await user.type(subject, "!");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
    expect(campaignsApi.updateSequenceStep.mock.calls[0][3]).not.toHaveProperty("email_cc");
  });
});

describe("CampaignCopiesCard", () => {
  const campaign = {
    id: "camp-1",
    status: "DRAFT",
    version: 2,
    email_cc: [],
    email_bcc: [],
    stop_on_participant_reply: true,
  } as unknown as CampaignDetail;

  it("saves campaign CC and shows the save warning", async () => {
    const user = userEvent.setup();
    campaignsApi.updateCampaign.mockResolvedValue({
      ...campaign,
      version: 3,
      email_cc: ["lead1@target.test"],
      cc_warnings: ["lead1@target.test is also a lead in this campaign, so it won't be copied on these emails"],
    });
    const onSaved = vi.fn();
    withQuery(
      <CampaignCopiesCard
        workspaceId="ws"
        campaign={campaign}
        editable
        recipients={1}
        onSaved={onSaved}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Add CC/BCC" }));
    await user.type(screen.getByLabelText("CC"), "lead1@target.test{Enter}");
    await user.click(screen.getByLabelText(/Stop the lead's sequence/));
    await user.click(screen.getByRole("button", { name: "Save CC/BCC" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(campaignsApi.updateCampaign.mock.calls[0][2]).toEqual({
      expected_version: 2,
      email_cc: ["lead1@target.test"],
      email_bcc: [],
      stop_on_participant_reply: false,
    });
    expect(await screen.findByText(/is also a lead in this campaign/)).toBeInTheDocument();
    expect(screen.getByText(/Opens from CC\/BCC recipients are counted as the lead's opens/)).toBeInTheDocument();
  });

  it("is read-only when the campaign can't be edited", () => {
    withQuery(
      <CampaignCopiesCard
        workspaceId="ws"
        campaign={{ ...campaign, email_cc: ["boss@client.test"] } as CampaignDetail}
        editable={false}
        recipients={2}
        onSaved={() => {}}
      />,
    );
    expect(screen.getByText("boss@client.test")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save CC/BCC" })).toBeNull();
    expect(screen.getByText(/counts as 2 recipients/)).toBeInTheDocument();
    // F5: it needs that many free slots at once, so it may wait on a busy mailbox.
    expect(screen.getByText(/may wait longer on a busy mailbox/)).toBeInTheDocument();
  });
});
