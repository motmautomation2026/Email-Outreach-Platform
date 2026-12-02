import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Lead } from "@/types/domain";

const { createLead, updateLead } = vi.hoisted(() => ({
  createLead: vi.fn(),
  updateLead: vi.fn(),
}));
vi.mock("@/lib/leads-api", () => ({
  createLead,
  updateLead,
  addLeadListMember: vi.fn(),
  listLeadLists: vi.fn().mockResolvedValue({ items: [] }),
}));
vi.mock("@/lib/workspace-context", () => ({
  useWorkspace: () => ({ activeWorkspaceId: "ws-1" }),
}));

import { AddLeadDialog } from "./add-lead-dialog";

const MESSAGE = "Enter a valid phone number, e.g. 98765 43210 or +44 20 7946 0958";

function setup(lead?: Lead) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <AddLeadDialog open onOpenChange={() => {}} lead={lead} />
    </QueryClientProvider>,
  );
}

async function createWithPhone(phone: string) {
  createLead.mockResolvedValue({ id: "lead-1" });
  setup();
  await userEvent.type(screen.getByLabelText(/Email/), "ada@example.com");
  if (phone) await userEvent.type(screen.getByLabelText("Phone"), phone);
  await userEvent.click(screen.getByRole("button", { name: "Create lead" }));
}

describe("AddLeadDialog phone validation", () => {
  afterEach(() => vi.clearAllMocks());

  it.each(["9876543210", "+44 20 7946 0958"])("accepts %s", async (phone) => {
    await createWithPhone(phone);
    expect(createLead).toHaveBeenCalledTimes(1);
    expect(createLead.mock.calls[0][1]).toMatchObject({ phone });
    expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument();
  });

  it("allows an empty phone", async () => {
    await createWithPhone("");
    expect(createLead.mock.calls[0][1]).toMatchObject({ phone: null });
  });

  it.each(["12345", "987654321012", "abc"])("rejects %s inline", async (phone) => {
    await createWithPhone(phone);
    expect(await screen.findByText(MESSAGE)).toBeInTheDocument();
    expect(screen.getByLabelText("Phone")).toHaveAttribute("aria-invalid", "true");
    expect(createLead).not.toHaveBeenCalled();
  });

  const stored = {
    id: "lead-1",
    email: "ada@example.com",
    first_name: "Ada",
    version: 3,
    custom_fields: {},
  } as unknown as Lead;

  it("shows a stored number in international format and does not resend it", async () => {
    updateLead.mockResolvedValue({ ...stored, version: 4 });
    setup({ ...stored, phone: "+919876543210" });
    expect(screen.getByLabelText("Phone")).toHaveValue("+91 98765 43210");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateLead).toHaveBeenCalledTimes(1);
    expect(updateLead.mock.calls[0][2]).not.toHaveProperty("phone");
  });

  it("does not block saving a lead whose older stored phone is untouched", async () => {
    updateLead.mockResolvedValue({ ...stored, version: 4 });
    setup({ ...stored, phone: "555-1234 ext 9" });
    expect(screen.getByLabelText("Phone")).toHaveValue("555-1234 ext 9");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateLead).toHaveBeenCalledTimes(1);
    expect(updateLead.mock.calls[0][2]).not.toHaveProperty("phone");
  });

  it("validates a changed phone on edit", async () => {
    setup({ ...stored, phone: "+919876543210" });
    const input = screen.getByLabelText("Phone");
    await userEvent.clear(input);
    await userEvent.type(input, "12345");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText(MESSAGE)).toBeInTheDocument();
    expect(updateLead).not.toHaveBeenCalled();
  });
});
