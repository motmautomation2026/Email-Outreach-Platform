// I-100 / ADR-0029: the step dialog with NEXT_PUBLIC_NEW_EMAIL_EDITOR on.
// Flag off is covered by the existing dialog tests (unchanged).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const campaignsApi = vi.hoisted(() => ({
  updateSequenceStep: vi.fn(),
  listSequencePreviewRecipients: vi.fn(),
  sendSequenceStepTestEmail: vi.fn(),
  getStepAttachmentUrl: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => campaignsApi);

const templatesApi = vi.hoisted(() => ({
  previewTemplate: vi.fn(),
  listTemplates: vi.fn(),
  getTemplate: vi.fn(),
  createTemplate: vi.fn(),
}));
vi.mock("@/lib/templates-api", () => templatesApi);

import { ToastProvider } from "@/components/ui/toast";
import type { SequenceStep } from "@/types/domain";

import { EmailStepDialog } from "./email-step-dialog";

const BLOCK = "display:block;max-width:100%;height:auto;border:0";

function makeStep(overrides: Partial<SequenceStep> = {}): SequenceStep {
  return {
    id: "e1",
    sequence_id: "seq-1",
    campaign_id: "camp-1",
    position: 1,
    kind: "EMAIL",
    email_subject: "Hello",
    email_body_html: '<p>Hi {{first_name}}</p><p><img src="cid:a" width="600"><img src="cid:b" width="600"></p>',
    email_preheader: null,
    email_variable_schema: {},
    email_editor_mode: "VISUAL",
    wait_duration_minutes: null,
    source_template_version_id: null,
    version: 4,
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

function setup(step: SequenceStep) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <EmailStepDialog
          open
          workspaceId="ws-1"
          campaignId="camp-1"
          step={step}
          stepNumber={1}
          day={1}
          previousEmailDay={null}
          precedingWait={null}
          readOnly={false}
          canTestSend
          mailboxes={[]}
          onClose={vi.fn()}
          onSaved={vi.fn()}
          onRefetch={vi.fn()}
          onLocked={vi.fn()}
        />
      </ToastProvider>
    </QueryClientProvider>,
  );
}

function editInCodeView(change: (html: string) => string) {
  fireEvent.click(screen.getByRole("button", { name: "Code view" }));
  const textarea = screen.getByLabelText("HTML source") as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: change(textarea.value) } });
}

const CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const FIREFOX_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0";

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "true");
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(CHROME_UA);
  campaignsApi.listSequencePreviewRecipients.mockResolvedValue({
    source: "NONE",
    items: [],
    total: 0,
    next_cursor: null,
  });
  campaignsApi.getStepAttachmentUrl.mockResolvedValue({ url: "https://signed.example/x" });
  templatesApi.previewTemplate.mockImplementation(async (_ws: string, input: { subject: string; body_html: string }) => ({
    subject: input.subject,
    body_html: input.body_html,
    preheader: "",
    detected_variables: [],
    missing_variables: [],
  }));
  campaignsApi.updateSequenceStep.mockImplementation(async (_w, _c, _s, payload: Record<string, unknown>) =>
    makeStep({
      email_body_html: payload.email_body_html as string,
      email_editor_mode: payload.email_editor_mode as "HTML" | "VISUAL",
      email_subject: (payload.email_subject as string) ?? "Hello",
      version: 5,
    }),
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.clearAllMocks();
});

describe("EmailStepDialog with the document editor", () => {
  it("has one editor: no mode switch, no Edit text, no switch warnings", () => {
    setup(makeStep({ email_body_html: "<table><tr><td>Layout</td></tr></table>" }));
    expect(screen.getByTitle("Email body")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /edit html source|switch to visual/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit text" })).toBeNull();
    expect(screen.queryByText(/kept in HTML mode/i)).toBeNull();
  });

  it("opens the preview and test send only on request", () => {
    setup(makeStep());
    expect(screen.queryByRole("tab", { name: /email preview/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(screen.getByRole("tab", { name: /email preview/i })).toBeInTheDocument();
  });

  it("has nothing to save until something is edited", () => {
    setup(makeStep());
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("a subject-only edit keeps the step's mode and body", async () => {
    const step = makeStep();
    setup(step);
    fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "Hello again" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
    const payload = campaignsApi.updateSequenceStep.mock.calls[0][3];
    expect(payload.email_editor_mode).toBe("VISUAL");
    expect(payload.email_body_html).toBe(step.email_body_html);
  });

  it("a body edit of a VISUAL step saves HTML with the block-image styles and blank lines it was sent with", async () => {
    setup(makeStep({ email_body_html: "<p></p>" + makeStep().email_body_html + "<p></p><p>Bye</p>" }));
    editInCodeView((html) => html.replace("Hi", "Hello"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
    const payload = campaignsApi.updateSequenceStep.mock.calls[0][3];
    expect(payload.email_editor_mode).toBe("HTML");
    expect(payload.email_body_html).toBe(
      `<p>Hello {{first_name}}</p><p><img src="cid:a" width="600" style="${BLOCK}"><img src="cid:b" width="600" style="${BLOCK}"></p><p><br></p><p>Bye</p>`,
    );
  });

  it("trims blank lines around the body only when an edited body is saved (I-103)", async () => {
    const body = "<p></p><p></p><div>Dear {{first_name}} ,</div><p></p><div>We make coils.</div><p><br></p>";
    setup(makeStep({ email_body_html: body, email_editor_mode: "HTML" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "New subject" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalledTimes(1));
    expect(campaignsApi.updateSequenceStep.mock.calls[0][3].email_body_html).toBe(body);
    cleanup();
    setup(makeStep({ email_body_html: body, email_editor_mode: "HTML" }));
    editInCodeView((html) => html.replace("coils", "slitters"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalledTimes(2));
    expect(campaignsApi.updateSequenceStep.mock.calls[1][3].email_body_html).toBe(
      "<div>Dear {{first_name}} ,</div><p></p><div>We make slitters.</div>",
    );
  });

  it("a body edit of an HTML step is saved exactly as edited", async () => {
    const body = '<div dir="ltr"><table cellpadding="0"><tbody><tr><td>&#9656; One</td></tr></tbody></table><img src="https://e.com/a.png" width="600"></div>';
    setup(makeStep({ email_body_html: body, email_editor_mode: "HTML" }));
    editInCodeView((html) => html.replace("One", "Two"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(campaignsApi.updateSequenceStep).toHaveBeenCalled());
    const payload = campaignsApi.updateSequenceStep.mock.calls[0][3];
    expect(payload).toMatchObject({ email_editor_mode: "HTML", email_body_html: body.replace("One", "Two") });
  });
});

describe("EmailStepDialog with the flag off", () => {
  it("keeps the existing editor", () => {
    vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "");
    setup(makeStep({ email_body_html: "<p>Hi</p>" }));
    expect(screen.queryByTitle("Email body")).toBeNull();
    expect(screen.getByRole("button", { name: /edit html source/i })).toBeInTheDocument();
  });

  it("keeps the existing editor in Firefox even with the flag on", () => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(FIREFOX_UA);
    setup(makeStep({ email_body_html: "<p>Hi</p>" }));
    expect(screen.queryByTitle("Email body")).toBeNull();
    expect(screen.getByRole("button", { name: /edit html source/i })).toBeInTheDocument();
  });
});
