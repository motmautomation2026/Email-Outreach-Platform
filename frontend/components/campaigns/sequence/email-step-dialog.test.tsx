import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const campaignsApi = vi.hoisted(() => ({
  updateSequenceStep: vi.fn(),
  listSequencePreviewRecipients: vi.fn(),
  sendSequenceStepTestEmail: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => campaignsApi);

const templatesApi = vi.hoisted(() => ({
  previewTemplate: vi.fn(),
  listTemplates: vi.fn(),
  getTemplate: vi.fn(),
  createTemplate: vi.fn(),
}));
vi.mock("@/lib/templates-api", () => templatesApi);

// Pass-through that counts the (expensive) HTML -> visual round-trip check.
const switchCheck = vi.hoisted(() => ({ calls: 0 }));
vi.mock("@/components/email-editor/email-html", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/email-editor/email-html")>();
  return {
    ...actual,
    visualSwitchLoss: (html: string) => {
      switchCheck.calls += 1;
      return actual.visualSwitchLoss(html);
    },
  };
});

import { ToastProvider } from "@/components/ui/toast";
import { ApiError } from "@/lib/api-client";
import type { CampaignMailbox, SequenceStep } from "@/types/domain";

import { EmailStepDialog } from "./email-step-dialog";

function makeStep(overrides: Partial<SequenceStep> = {}): SequenceStep {
  return {
    id: "e2",
    sequence_id: "seq-1",
    campaign_id: "camp-1",
    position: 3,
    kind: "EMAIL",
    email_subject: "Quick question, {{first_name|there}}",
    email_body_html: "<p>Hi {{first_name|there}},</p>",
    email_preheader: null,
    email_variable_schema: {},
    wait_duration_minutes: null,
    source_template_version_id: null,
    version: 4,
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

const wait: SequenceStep = {
  ...makeStep(),
  id: "w1",
  position: 2,
  kind: "WAIT",
  email_subject: null,
  email_body_html: null,
  wait_duration_minutes: 2880,
  version: 2,
};

const mailboxes: CampaignMailbox[] = [
  {
    mailbox_id: "mb-1",
    provider: "GMAIL",
    email_address: "sales@acme.test",
    sender_display_name: "Sam Sales",
    connection_state: "CONNECTED",
    health_state: "HEALTHY",
    policy_state: "ENABLED",
    policy_reason: null,
    active: true,
    allocation_position: 1,
  },
];

type Overrides = Partial<React.ComponentProps<typeof EmailStepDialog>>;

function setup(overrides: Overrides = {}) {
  const props: React.ComponentProps<typeof EmailStepDialog> = {
    open: true,
    workspaceId: "ws-1",
    campaignId: "camp-1",
    step: makeStep(),
    stepNumber: 2,
    day: 3,
    previousEmailDay: 1,
    precedingWait: wait,
    readOnly: false,
    canTestSend: true,
    mailboxes,
    onClose: vi.fn(),
    onSaved: vi.fn(),
    onRefetch: vi.fn().mockResolvedValue({ step: makeStep({ version: 5 }), wait }),
    onLocked: vi.fn(),
    ...overrides,
  };
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <EmailStepDialog {...props} />
    </QueryClientProvider>,
  );
  return { props, ...utils };
}

// Body edits go through the HTML source textarea: it is a plain input, so it is
// reliable in jsdom, and it exercises the same value/dirty path as the visual editor.
async function editBodySource(user: ReturnType<typeof userEvent.setup>, html: string) {
  await user.click(screen.getByRole("button", { name: /edit html source/i }));
  const textarea = await screen.findByLabelText("HTML source");
  await user.clear(textarea);
  await user.click(textarea);
  await user.paste(html);
}

const noAudience = { source: "NONE", items: [], total: 0, next_cursor: null };

beforeEach(() => {
  campaignsApi.listSequencePreviewRecipients.mockResolvedValue(noAudience);
  templatesApi.previewTemplate.mockImplementation(
    async (_ws: string, input: { subject: string; body_html: string; preheader?: string | null }) => ({
      subject: input.subject.replace("{{first_name|there}}", "Alex"),
      body_html: input.body_html.replace("{{first_name|there}}", "Alex"),
      preheader: input.preheader ?? "",
      detected_variables: ["first_name"],
      missing_variables: [],
    }),
  );
  templatesApi.listTemplates.mockResolvedValue({ items: [], next_cursor: null });
  vi.spyOn(window, "confirm").mockReturnValue(true);
});

afterEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("EmailStepDialog", () => {
  it("loads the saved step into the editor fields", async () => {
    setup();
    expect(await screen.findByLabelText("Subject", { selector: "input" })).toHaveValue(
      "Quick question, {{first_name|there}}",
    );
    expect(screen.getByRole("dialog", { name: "Step 2" })).toBeInTheDocument();
    await waitFor(() => {
      expect(document.querySelector(".ProseMirror")).toHaveTextContent("Hi {{first_name|there}},");
    });
    expect(screen.getByLabelText(/start this step on day/i)).toHaveValue(3);
  });

  it("shows a live preview with From, To and the rendered subject", async () => {
    setup();
    expect(await screen.findByText(/Subject:/)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByText("Quick question, Alex", { exact: false })).toBeInTheDocument(),
    );
    expect(screen.getByLabelText("From")).toHaveDisplayValue("Sam Sales <sales@acme.test>");
    expect(
      screen.getByText(
        (_, el) =>
          el?.tagName === "P" && /^To:\s*Alex Taylor <alex.taylor@acme.example.com>/.test(el.textContent ?? ""),
      ),
    ).toBeInTheDocument();
    expect(screen.getByTitle("Email preview")).toHaveAttribute("sandbox", "");
  });

  it("keeps blank lines from the editor in the preview (I-83)", async () => {
    // The server fills empty paragraphs so they take up a line.
    templatesApi.previewTemplate.mockResolvedValue({
      subject: "s",
      body_html: "<p>A</p><p><br></p><p><br></p><p>B</p>",
      preheader: "",
      detected_variables: [],
      missing_variables: [],
    });
    const body = "<p>A</p><p></p><p></p><p>B</p>";
    setup({ step: makeStep({ email_body_html: body }) });

    await waitFor(() =>
      expect(screen.getByTitle("Email preview").getAttribute("srcdoc")).toContain(
        "<p>A</p><p><br></p><p><br></p><p>B</p>",
      ),
    );
    expect(templatesApi.previewTemplate).toHaveBeenLastCalledWith(
      "ws-1",
      expect.objectContaining({ body_html: body }),
    );
  });

  it("re-renders the preview as the subject and pre-header change", async () => {
    const user = userEvent.setup();
    setup();
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    // Whole values in one change each: this is about the preview following the
    // fields, not about typing; 29 separate keystrokes made it time out under load.
    await user.clear(subject);
    await user.paste("Brand new subject");
    await user.click(screen.getByRole("button", { name: /set pre-header/i }));
    await user.click(screen.getByLabelText("Pre-header"));
    await user.paste("Short teaser");

    await waitFor(() =>
      expect(templatesApi.previewTemplate).toHaveBeenLastCalledWith(
        "ws-1",
        expect.objectContaining({
          subject: "Brand new subject",
          preheader: "Short teaser",
        }),
      ),
    );
    expect(await screen.findByText("Brand new subject")).toBeInTheDocument();
    expect(screen.getByText(/Pre-header:/)).toBeInTheDocument();
  });

  it("surfaces preview problems such as an unknown variable", async () => {
    templatesApi.previewTemplate.mockRejectedValue(
      new ApiError("Unknown variable 'nope' in body", 422, "validation_error", null),
    );
    setup();
    expect(await screen.findByText(/Unknown variable 'nope' in body/)).toBeInTheDocument();
  });

  it("inserts a variable into the subject at the caret", async () => {
    const user = userEvent.setup();
    setup({ step: makeStep({ email_subject: "Hello " }) });
    const subject = (await screen.findByLabelText("Subject", {
      selector: "input",
    })) as HTMLInputElement;
    await user.click(subject);
    await user.keyboard("{End}");

    await user.click(screen.getByRole("button", { name: /insert variable in subject/i }));
    await user.click(await screen.findByRole("button", { name: "Company" }));

    expect(subject).toHaveValue("Hello {{company}}");
  });

  it("keeps Save disabled until something changes, then saves only through the API with the step version", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep.mockResolvedValue(
      makeStep({ version: 5, email_subject: "Updated subject" }),
    );
    const save = await screen.findByRole("button", { name: /^save$/i });
    expect(save).toBeDisabled();

    const subject = screen.getByLabelText("Subject", { selector: "input" });
    await user.clear(subject);
    await user.type(subject, "Updated subject");
    expect(save).toBeEnabled();
    await user.click(save);

    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenCalledWith("ws-1", "camp-1", "e2", {
        expected_version: 4,
        email_subject: "Updated subject",
        email_body_html: "<p>Hi {{first_name|there}},</p>",
        email_editor_mode: "VISUAL",
        email_preheader: "",
      }),
    );
    // Day is unchanged, so the preceding wait is not touched.
    expect(campaignsApi.updateSequenceStep).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(props.onClose).toHaveBeenCalled());
    expect(props.onSaved).toHaveBeenCalledWith({
      step: expect.objectContaining({ email_subject: "Updated subject" }),
    });
  });

  it("does not save an empty subject", async () => {
    const user = userEvent.setup();
    setup();
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.clear(subject);
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText(/add a subject before saving/i)).toBeInTheDocument();
    expect(campaignsApi.updateSequenceStep).not.toHaveBeenCalled();
  });

  it("warns about an empty body but lets the draft be saved", async () => {
    const user = userEvent.setup();
    setup();
    campaignsApi.updateSequenceStep.mockResolvedValue(makeStep({ email_body_html: "" }));
    await screen.findByLabelText("Subject", { selector: "input" });
    await editBodySource(user, "<p></p>");

    expect((await screen.findAllByText(/body is empty/i)).length).toBeGreaterThan(0);
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
  });

  it("asks before discarding unsaved changes and stays open when declined", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    vi.mocked(window.confirm).mockReturnValue(false);
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.type(subject, " edited");

    await user.click(screen.getByRole("button", { name: /^cancel$/i }));
    expect(window.confirm).toHaveBeenCalledWith(expect.stringMatching(/discard/i));
    expect(props.onClose).not.toHaveBeenCalled();

    vi.mocked(window.confirm).mockReturnValue(true);
    await user.click(screen.getByRole("button", { name: /^cancel$/i }));
    expect(props.onClose).toHaveBeenCalled();
  });

  it("closes without a prompt when nothing changed", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    await screen.findByRole("button", { name: /^save$/i });
    await user.click(screen.getByRole("button", { name: /^cancel$/i }));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(props.onClose).toHaveBeenCalled();
  });

  it("registers a beforeunload guard only while there are unsaved changes", async () => {
    const user = userEvent.setup();
    setup();
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    const clean = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(clean);
    expect(clean.defaultPrevented).toBe(false);

    await user.type(subject, "x");
    const dirty = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(dirty);
    expect(dirty.defaultPrevented).toBe(true);
  });

  it("changes the wait before this step when the start day changes", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep.mockResolvedValue({ ...wait, version: 3, wait_duration_minutes: 7200 });
    const day = await screen.findByLabelText(/start this step on day/i);
    await user.clear(day);
    await user.type(day, "6");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    // Only the wait changes: Day 6 is 5 days after Day 1.
    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenCalledWith("ws-1", "camp-1", "w1", {
        expected_version: 2,
        wait_duration_minutes: 7200,
      }),
    );
    expect(campaignsApi.updateSequenceStep).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(props.onClose).toHaveBeenCalled());
  });

  it("rejects a start day that is not after the previous email", async () => {
    const user = userEvent.setup();
    setup();
    const day = await screen.findByLabelText(/start this step on day/i);
    await user.clear(day);
    await user.type(day, "1");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findAllByText(/choose a whole day after day 1/i)).not.toHaveLength(0);
    expect(campaignsApi.updateSequenceStep).not.toHaveBeenCalled();
  });

  it("locks the start day for the first step", async () => {
    setup({ precedingWait: null, previousEmailDay: null, day: 1, stepNumber: 1 });
    expect(await screen.findByLabelText(/start this step on day/i)).toBeDisabled();
    expect(screen.getByText(/scheduled as soon as the campaign starts/i)).toBeInTheDocument();
  });

  it("reports a partial save when the email saves but the timing does not", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep
      .mockResolvedValueOnce(makeStep({ version: 5, email_subject: "New" }))
      .mockRejectedValueOnce(new ApiError("Wait is out of range", 422, "validation_error", null));
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.clear(subject);
    await user.type(subject, "New");
    const day = screen.getByLabelText(/start this step on day/i);
    await user.clear(day);
    await user.type(day, "5");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(
      await screen.findByText(/your email was saved, but the timing couldn.t be updated/i),
    ).toBeInTheDocument();
    expect(props.onClose).not.toHaveBeenCalled();
    expect(props.onSaved).toHaveBeenCalledWith({
      step: expect.objectContaining({ email_subject: "New" }),
    });
  });

  it("handles a stale version: keep my edits retries against the newer version", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep
      .mockRejectedValueOnce(new ApiError("Step was modified", 409, "conflict", null))
      .mockResolvedValueOnce(makeStep({ version: 6, email_subject: "Mine" }));
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.clear(subject);
    await user.type(subject, "Mine");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText(/changed somewhere else/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /keep my edits/i }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenLastCalledWith(
        "ws-1",
        "camp-1",
        "e2",
        expect.objectContaining({ expected_version: 5, email_subject: "Mine" }),
      ),
    );
    await waitFor(() => expect(props.onClose).toHaveBeenCalled());
  });

  it("handles a stale version: reload latest discards local edits", async () => {
    const user = userEvent.setup();
    const { props } = setup({
      onRefetch: vi
        .fn()
        .mockResolvedValue({ step: makeStep({ version: 5, email_subject: "Server copy" }), wait }),
    });
    campaignsApi.updateSequenceStep.mockRejectedValueOnce(
      new ApiError("Step was modified", 409, "conflict", null),
    );
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.clear(subject);
    await user.type(subject, "Mine");
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await user.click(await screen.findByRole("button", { name: /reload latest/i }));

    await waitFor(() => expect(subject).toHaveValue("Server copy"));
    expect(props.onRefetch).toHaveBeenCalled();
  });

  it("tells the user when the campaign stopped being a draft", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep.mockRejectedValue(
      new ApiError("Sequence can only be edited while the campaign is DRAFT", 409, "state_conflict", null),
    );
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.type(subject, "!");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText(/no longer a draft/i)).toBeInTheDocument();
    expect(props.onLocked).toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
    // The user's text is still there to copy.
    expect(subject).toHaveValue("Quick question, {{first_name|there}}!");
  });

  it("keeps edits and shows the error when a save fails", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    campaignsApi.updateSequenceStep.mockRejectedValue(new TypeError("Failed to fetch"));
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.type(subject, "!");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findByText(/couldn.t save your changes/i)).toBeInTheDocument();
    expect(props.onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /^save$/i })).toBeEnabled();
  });

  it("shows server validation errors, such as an unknown variable, on save", async () => {
    const user = userEvent.setup();
    setup();
    campaignsApi.updateSequenceStep.mockRejectedValue(
      new ApiError("Unknown variable 'bogus' in body", 422, "validation_error", null),
    );
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.type(subject, "!");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    expect(await screen.findAllByText(/Unknown variable 'bogus' in body/)).not.toHaveLength(0);
  });

  it("applies a chosen template and saves it as the step's source", async () => {
    const user = userEvent.setup();
    templatesApi.listTemplates.mockResolvedValue({
      items: [{ id: "t1", name: "Intro", subject: "Intro subject", current_version_id: "tv-9" }],
      next_cursor: null,
    });
    templatesApi.getTemplate.mockResolvedValue({
      id: "t1",
      name: "Intro",
      archived_at: null,
      current_version_id: "tv-9",
      subject: "Intro for {{first_name}}",
      body_html: "<p>Template body {{company}}</p>",
      preheader: "Template teaser",
    });
    campaignsApi.updateSequenceStep.mockResolvedValue(makeStep({ version: 5 }));
    const { props } = setup();
    await screen.findByLabelText("Subject", { selector: "input" });

    await user.click(screen.getByRole("button", { name: /^template$/i }));
    await user.click(await screen.findByRole("button", { name: /intro/i }));

    // Existing content triggers a replace confirmation.
    expect(window.confirm).toHaveBeenCalledWith(expect.stringMatching(/intro/i));
    expect(screen.getByLabelText("Subject", { selector: "input" })).toHaveValue(
      "Intro for {{first_name}}",
    );
    expect(await screen.findByLabelText("Pre-header")).toHaveValue("Template teaser");
    await waitFor(() =>
      expect(document.querySelector(".ProseMirror")).toHaveTextContent("Template body {{company}}"),
    );
    expect(screen.getByText(/started from the "Intro" template/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenCalledWith(
        "ws-1",
        "camp-1",
        "e2",
        expect.objectContaining({
          email_subject: "Intro for {{first_name}}",
          email_preheader: "Template teaser",
          source_template_version_id: "tv-9",
        }),
      ),
    );
    expect(props.onClose).toHaveBeenCalled();
  });

  it("keeps the current content when the template replace prompt is declined", async () => {
    const user = userEvent.setup();
    templatesApi.listTemplates.mockResolvedValue({
      items: [{ id: "t1", name: "Intro", subject: "S", current_version_id: "tv-9" }],
      next_cursor: null,
    });
    templatesApi.getTemplate.mockResolvedValue({
      id: "t1",
      name: "Intro",
      archived_at: null,
      current_version_id: "tv-9",
      subject: "Other",
      body_html: "<p>Other</p>",
      preheader: null,
    });
    setup();
    vi.mocked(window.confirm).mockReturnValue(false);
    await screen.findByLabelText("Subject", { selector: "input" });
    await user.click(screen.getByRole("button", { name: /^template$/i }));
    await user.click(await screen.findByRole("button", { name: /intro/i }));

    expect(screen.getByLabelText("Subject", { selector: "input" })).toHaveValue(
      "Quick question, {{first_name|there}}",
    );
  });

  it("explains when a template was deleted after the list loaded", async () => {
    const user = userEvent.setup();
    templatesApi.listTemplates.mockResolvedValue({
      items: [{ id: "gone", name: "Old", subject: "S", current_version_id: "tv" }],
      next_cursor: null,
    });
    templatesApi.getTemplate.mockRejectedValue(new ApiError("Not found", 404, "not_found", null));
    setup();
    await screen.findByLabelText("Subject", { selector: "input" });
    await user.click(screen.getByRole("button", { name: /^template$/i }));
    await user.click(await screen.findByRole("button", { name: /^old/i }));

    expect(await screen.findByText(/no longer exists/i)).toBeInTheDocument();
  });

  it("does not offer archived templates", async () => {
    const user = userEvent.setup();
    templatesApi.listTemplates.mockResolvedValue({ items: [], next_cursor: null });
    setup();
    await screen.findByLabelText("Subject", { selector: "input" });
    await user.click(screen.getByRole("button", { name: /^template$/i }));

    await screen.findByText(/you have no templates yet/i);
    expect(templatesApi.listTemplates).toHaveBeenCalledWith(
      "ws-1",
      expect.objectContaining({ status: "ACTIVE" }),
    );
  });

  it("saves the current content as a template without changing the step", async () => {
    const user = userEvent.setup();
    templatesApi.createTemplate.mockResolvedValue({ id: "new" });
    setup();
    await screen.findByLabelText("Subject", { selector: "input" });

    await user.click(screen.getByRole("button", { name: /save as template/i }));
    await user.type(await screen.findByLabelText(/template name/i), "My template");
    await user.click(screen.getByRole("button", { name: /save template/i }));

    await waitFor(() =>
      expect(templatesApi.createTemplate).toHaveBeenCalledWith("ws-1", {
        name: "My template",
        subject: "Quick question, {{first_name|there}}",
        body_html: "<p>Hi {{first_name|there}},</p>",
        preheader: null,
      }),
    );
    expect(await screen.findByText(/saved as .*my template/i)).toBeInTheDocument();
    expect(campaignsApi.updateSequenceStep).not.toHaveBeenCalled();
  });

  it("lets you switch between Content Guide and Email Preview", async () => {
    const user = userEvent.setup();
    setup();
    await screen.findByText(/Subject:/);
    await user.click(screen.getByRole("tab", { name: /content guide/i }));
    expect(await screen.findByText(/writing tips/i)).toBeInTheDocument();
    expect(await screen.findByText("{{first_name}}")).toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: /email preview/i }));
    expect(await screen.findByText(/Subject:/)).toBeInTheDocument();
  });

  it("warns in the guide when a variable has no value and no fallback", async () => {
    const user = userEvent.setup();
    templatesApi.previewTemplate.mockResolvedValue({
      subject: "Hi",
      body_html: "<p>Hi</p>",
      preheader: "",
      detected_variables: ["company"],
      missing_variables: ["company"],
    });
    setup();
    await user.click(await screen.findByRole("tab", { name: /content guide/i }));
    expect(await screen.findByText(/has no value for \{\{company\}\} and no fallback/i)).toBeInTheDocument();
  });

  it("asks to assign a sender when the campaign has no mailbox", async () => {
    setup({ mailboxes: [] });
    const link = await screen.findByRole("link", { name: /assign a sender/i });
    expect(link).toHaveAttribute("href", "/app/campaigns/camp-1/senders");
  });

  it("is read-only when editing is not allowed", async () => {
    setup({ readOnly: true });
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    expect(subject).toHaveAttribute("readonly");
    expect(screen.queryByRole("button", { name: /^save$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /save as template/i })).not.toBeInTheDocument();
    expect(screen.getByText(/can.t be edited now/i)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^close$/i })).toHaveLength(2);
    expect(screen.getByLabelText("Bold")).toBeDisabled();
  });

  it("opens HTML the visual editor can't keep in source mode with an explanation", async () => {
    const html = "<style>td{color:red}</style><table><tr><td>cell</td></tr></table>";
    setup({ step: makeStep({ email_body_html: html }) });
    expect(await screen.findByLabelText("HTML source")).toHaveValue(html);
    expect(screen.getByText(/kept in HTML mode to preserve it exactly/i)).toBeInTheDocument();
  });

  it("keeps a step saved in HTML mode in HTML mode even when the visual editor could show it", async () => {
    setup({ step: makeStep({ email_editor_mode: "HTML" }) });
    expect(await screen.findByLabelText("HTML source")).toHaveValue("<p>Hi {{first_name|there}},</p>");
    expect(screen.queryByText(/kept in HTML mode/i)).not.toBeInTheDocument();
  });

  it("does not offer a switch to visual that would lose layout, and says what would be lost (I-98)", async () => {
    const user = userEvent.setup();
    const html =
      '<style>.x{color:red}</style><table width="600"><tr><td class="x">cell</td></tr></table><!--[if mso]><p>o</p><![endif]-->';
    setup({ step: makeStep({ email_body_html: html, email_editor_mode: "HTML" }) });
    await screen.findByLabelText("HTML source");

    const button = screen.getByRole("button", { name: /switch to visual editor/i });
    await waitFor(() => expect(button).toBeDisabled());
    const reason = button.getAttribute("title") ?? "";
    expect(reason).toMatch(/1 <style> block/);
    expect(reason).toMatch(/Outlook conditional comment/);
    expect(screen.getByText(reason)).toBeInTheDocument(); // also read out (aria-describedby)
    await user.click(button);
    expect(window.confirm).not.toHaveBeenCalled();
    expect(screen.getByLabelText("HTML source")).toHaveValue(html);
    expect(screen.getByRole("button", { name: /^save$/i })).toBeDisabled();
  });

  it("checks the switch once typing pauses, not on every keystroke", async () => {
    const user = userEvent.setup();
    setup({ step: makeStep({ email_editor_mode: "HTML" }) });
    const source = await screen.findByLabelText("HTML source");
    const button = screen.getByRole("button", { name: /switch to visual editor/i });
    await waitFor(() => expect(button).toBeEnabled());
    switchCheck.calls = 0;

    await user.type(source, "abcdefghij");
    await waitFor(() => expect(switchCheck.calls).toBeGreaterThan(0));
    await new Promise((resolve) => setTimeout(resolve, 600));
    // Once after the pause (a stalled machine may add one); never once per key.
    expect(switchCheck.calls).toBeLessThan(4);
  });

  it("refuses a switch clicked before the check caught up, and says why at once", async () => {
    const user = userEvent.setup();
    setup({ step: makeStep({ email_editor_mode: "HTML" }) });
    const source = await screen.findByLabelText("HTML source");
    const button = screen.getByRole("button", { name: /switch to visual editor/i });
    await waitFor(() => expect(button).toBeEnabled());

    const lossy = "<style>p{color:red}</style><p>Hi</p>";
    await user.clear(source);
    await user.paste(lossy);
    await user.click(button);
    expect(screen.getByLabelText("HTML source")).toHaveValue(lossy);
    expect(button).toBeDisabled();
    expect(button.getAttribute("title")).toMatch(/1 <style> block/);
  });

  it("switches a table layout the visual editor keeps silently, without changing it", async () => {
    const user = userEvent.setup();
    const table =
      '<table width="600" bgcolor="#eeeeee"><tbody><tr><td valign="top" style="color:#c0392b">▸</td><td>Laser cutting</td></tr></tbody></table>';
    setup({ step: makeStep({ email_body_html: table, email_editor_mode: "HTML" }) });
    await screen.findByLabelText("HTML source");
    const button = screen.getByRole("button", { name: /switch to visual editor/i });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    await waitFor(() => expect(screen.queryByLabelText("HTML source")).not.toBeInTheDocument());
    expect(window.confirm).not.toHaveBeenCalled();
    // Back to HTML: the same table, byte for byte.
    await user.click(screen.getByRole("button", { name: /edit html source/i }));
    expect(await screen.findByLabelText("HTML source")).toHaveValue(table);
  });

  it("edits the text of an HTML email without touching its markup", async () => {
    const user = userEvent.setup();
    const html = '<style>p{color:red}</style><p class="a">Hello <b>there</b></p>';
    setup({ step: makeStep({ email_body_html: html, email_editor_mode: "HTML" }) });
    await screen.findByLabelText("HTML source");
    await user.click(screen.getByRole("button", { name: /edit text/i }));
    const field = screen.getByLabelText("Text 1");
    expect(field).toHaveValue("Hello");
    await user.clear(field);
    await user.type(field, "Hi & bye");
    await user.click(screen.getByRole("button", { name: /edit text/i }));
    expect(screen.getByLabelText("HTML source")).toHaveValue(
      '<style>p{color:red}</style><p class="a">Hi &amp; bye <b>there</b></p>',
    );
  });

  it("saves the HTML mode chosen by switching, with the body unchanged", async () => {
    const user = userEvent.setup();
    setup();
    campaignsApi.updateSequenceStep.mockResolvedValue(makeStep({ version: 5, email_editor_mode: "HTML" }));
    await user.click(await screen.findByRole("button", { name: /edit html source/i }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenCalledWith(
        "ws-1",
        "camp-1",
        "e2",
        expect.objectContaining({
          email_body_html: "<p>Hi {{first_name|there}},</p>",
          email_editor_mode: "HTML",
        }),
      ),
    );
  });

  describe("images, size and links (I-99)", () => {
    // Attached files: this suite's API mock has no image URLs to fetch.
    const photo = (id: string, size: number) => ({
      id,
      step_id: "e2",
      filename: `${id}.jpg`,
      content_type: "image/jpeg",
      size_bytes: size,
      disposition: "ATTACHMENT" as const,
      content_id: `cid${id}0000`,
      created_at: "",
    });

    it("shows the email size and warns above 500 KB", async () => {
      setup({ step: makeStep({ attachments: [photo("a", 1_100_000), photo("b", 1_100_000)] }) });
      expect(await screen.findByText(/Email size: 2\.1 MB/)).toHaveTextContent(
        /Large emails are more likely to land in spam/,
      );
    });

    it("shows a small email's size without a warning", async () => {
      setup();
      expect(await screen.findByText(/Email size: \d+ B$/)).toBeInTheDocument();
      expect(screen.queryByText(/more likely to land in spam/)).not.toBeInTheDocument();
    });

    it("renders the preview as the send will, for the step's editor mode", async () => {
      setup({ step: makeStep({ email_editor_mode: "HTML" }) });
      await waitFor(() =>
        expect(templatesApi.previewTemplate).toHaveBeenCalledWith(
          "ws-1",
          expect.objectContaining({ editor_mode: "HTML" }),
        ),
      );
    });

    it("warns on save about a white link with no background", async () => {
      const user = userEvent.setup();
      const body =
        '<p><a href="https://x.example"><span style="color: rgb(255, 255, 255);">Watch SureMono in Action ▶</span></a></p>';
      campaignsApi.updateSequenceStep.mockResolvedValue(
        makeStep({ version: 5, email_body_html: body, email_editor_mode: "HTML" }),
      );
      const client = new QueryClient();
      render(
        <QueryClientProvider client={client}>
          <ToastProvider>
            <EmailStepDialog
              open
              workspaceId="ws-1"
              campaignId="camp-1"
              step={makeStep({ email_body_html: body, email_editor_mode: "HTML" })}
              stepNumber={2}
              day={3}
              previousEmailDay={1}
              precedingWait={wait}
              readOnly={false}
              canTestSend
              mailboxes={mailboxes}
              onClose={vi.fn()}
              onSaved={vi.fn()}
              onRefetch={vi.fn()}
              onLocked={vi.fn()}
            />
          </ToastProvider>
        </QueryClientProvider>,
      );
      const subject = await screen.findByLabelText("Subject", { selector: "input" });
      await user.type(subject, "!");
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      expect(
        await screen.findByText(/This link may be invisible: “Watch SureMono in Action ▶”/),
      ).toBeInTheDocument();
    });

    it("shows the resized images' sizes after a save", async () => {
      const user = userEvent.setup();
      const { props } = setup({ step: makeStep({ attachments: [photo("a", 1_100_000)] }) });
      campaignsApi.updateSequenceStep.mockResolvedValue(
        makeStep({ version: 5, email_subject: "New", attachments: [photo("a", 230_000)] }),
      );
      const subject = await screen.findByLabelText("Subject", { selector: "input" });
      await user.clear(subject);
      await user.type(subject, "New");
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(props.onSaved).toHaveBeenCalled());
      expect(screen.getByText(/Email size: 225 KB/)).toBeInTheDocument();
    });
  });

  it("shows what the safety sanitizer will remove", async () => {
    templatesApi.previewTemplate.mockResolvedValue({
      subject: "s",
      body_html: "<p>x</p>",
      preheader: "",
      detected_variables: [],
      missing_variables: [],
      removed_content: ["1 script", "2 onclick attributes"],
    });
    setup();
    expect(
      await screen.findByText(/Removed for safety when you save: 1 script, 2 onclick attributes/),
    ).toBeInTheDocument();
  });

  it("warns about a variable typed as text and replaces it in one click", async () => {
    const user = userEvent.setup();
    setup({
      step: makeStep({ email_body_html: "<p>Dear First Name ,</p>", email_editor_mode: "HTML" }),
    });
    expect(await screen.findByText(/looks like a variable typed as text: “First Name”/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /replace with variables/i }));
    expect(screen.getByLabelText("HTML source")).toHaveValue("<p>Dear {{first_name}} ,</p>");
    expect(screen.queryByText(/looks like a variable typed as text/)).not.toBeInTheDocument();
  });

  it("warns about images hot-linked from Google and offers an upload", async () => {
    setup({
      step: makeStep({
        email_body_html: '<p><img src="https://lh3.googleusercontent.com/abc=s96"></p>',
        email_editor_mode: "HTML",
      }),
    });
    expect(await screen.findByText(/hot-linked from Google/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /upload to outly instead/i })).toBeInTheDocument();
  });

  it("closes on Escape through the same unsaved-changes guard", async () => {
    const user = userEvent.setup();
    const { props } = setup();
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    await user.type(subject, "!");
    vi.mocked(window.confirm).mockReturnValue(false);
    await user.keyboard("{Escape}");
    expect(window.confirm).toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it("traps focus inside the dialog", async () => {
    const user = userEvent.setup();
    setup();
    await screen.findByLabelText("Subject", { selector: "input" });
    const dialog = screen.getByRole("dialog", { name: "Step 2" });
    for (let i = 0; i < 60; i++) {
      await user.tab();
      expect(dialog.contains(document.activeElement)).toBe(true);
    }
    // Sanity: the close button is reachable from within the dialog.
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeInTheDocument();
  });
});

describe("EmailStepDialog: send in same thread", () => {
  const checkbox = () => screen.queryByRole("checkbox", { name: /send in same thread/i });

  it("is not offered on the first email", async () => {
    setup({ stepNumber: 1, day: 1, previousEmailDay: null, precedingWait: null });
    await screen.findByLabelText("Subject", { selector: "input" });
    expect(checkbox()).not.toBeInTheDocument();
  });

  it("loads the saved value and shows the reply subject instead of the subject input", async () => {
    setup({ step: makeStep({ email_same_thread: true }), replySubject: "Re: Hello" });
    expect(await screen.findByRole("checkbox", { name: /send in same thread/i })).toBeChecked();
    expect(screen.queryByLabelText("Subject", { selector: "input" })).not.toBeInTheDocument();
    expect(screen.getByText("Subject: Re: Hello")).toBeInTheDocument();
  });

  it("does not require a subject when checked, and saves the flag", async () => {
    const user = userEvent.setup();
    setup();
    campaignsApi.updateSequenceStep.mockResolvedValue(makeStep({ email_same_thread: true }));
    const subject = await screen.findByLabelText("Subject", { selector: "input" });
    expect(checkbox()).not.toBeChecked();
    await user.clear(subject);
    await user.click(checkbox() as HTMLElement);
    expect(screen.getByText("Subject: Re: (subject of the previous email)")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(campaignsApi.updateSequenceStep).toHaveBeenCalledWith("ws-1", "camp-1", "e2", {
        expected_version: 4,
        email_body_html: "<p>Hi {{first_name|there}},</p>",
        email_editor_mode: "VISUAL",
        email_preheader: "",
        email_same_thread: true,
      }),
    );
  });

  it("requires a subject again when unchecked", async () => {
    const user = userEvent.setup();
    setup({ step: makeStep({ email_same_thread: true, email_subject: null }) });
    await user.click((await screen.findByRole("checkbox", { name: /send in same thread/i })));
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    expect(await screen.findByText(/add a subject before saving/i)).toBeInTheDocument();
    expect(campaignsApi.updateSequenceStep).not.toHaveBeenCalled();
  });

  it("explains a refused threading change on a step leads already reached", async () => {
    const user = userEvent.setup();
    setup();
    campaignsApi.updateSequenceStep.mockRejectedValue(
      new ApiError("server text", 409, "step_locked", null),
    );
    await user.click((await screen.findByRole("checkbox", { name: /send in same thread/i })));
    expect(screen.getByText(/test sends use the saved/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    expect(
      await screen.findByText(
        "Leads have already reached this step, so its threading can't change.",
      ),
    ).toBeInTheDocument();
  });
});
