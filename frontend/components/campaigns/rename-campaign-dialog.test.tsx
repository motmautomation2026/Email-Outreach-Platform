import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const { renameCampaign } = vi.hoisted(() => ({ renameCampaign: vi.fn() }));
vi.mock("@/lib/campaigns-api", () => ({ renameCampaign }));

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock("@/components/ui/toast", () => ({ useToast: () => ({ toast }) }));

import {
  canRenameCampaign,
  RenameCampaignDialog,
} from "@/components/campaigns/rename-campaign-dialog";
import { ApiError } from "@/lib/api-client";

const campaign = { id: "camp-1", name: "Q1 Outbound", version: 4 };

async function open() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const onClose = vi.fn();
  const ui = (c = campaign) => (
    <QueryClientProvider client={client}>
      <RenameCampaignDialog workspaceId="ws-1" campaign={c} onClose={onClose} />
    </QueryClientProvider>
  );
  const { rerender } = render(ui());
  const input = screen.getByLabelText<HTMLInputElement>(/campaign name/i);
  await waitFor(() => expect(input).toHaveFocus());
  return { input, invalidate, onClose, rerender: (c: typeof campaign) => rerender(ui(c)) };
}

describe("RenameCampaignDialog", () => {
  afterEach(() => vi.clearAllMocks());

  it("opens with the name selected; typing and Enter saves the trimmed name", async () => {
    renameCampaign.mockResolvedValue({});
    const { input, invalidate, onClose } = await open();
    expect(input.value.slice(input.selectionStart ?? 0, input.selectionEnd ?? 0)).toBe(
      "Q1 Outbound",
    );

    await userEvent.keyboard("  Q2 Outbound {Enter}");

    expect(renameCampaign).toHaveBeenCalledWith("ws-1", "camp-1", {
      expected_version: 4,
      name: "Q2 Outbound",
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Campaign renamed"));
    // Every screen of the workspace that shows the name.
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["workspace", "ws-1"] });
    expect(onClose).toHaveBeenCalled();
  });

  it("Esc and Cancel close without saving", async () => {
    const { onClose } = await open();
    await userEvent.keyboard("Other{Escape}");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(2);
    expect(renameCampaign).not.toHaveBeenCalled();
  });

  it.each([
    ["   ", "Enter a campaign name."],
    ["x".repeat(201), "Use 200 characters or fewer."],
  ])("refuses a bad name inline", async (value, message) => {
    const { input } = await open();
    await userEvent.clear(input);
    await userEvent.click(input);
    await userEvent.paste(value);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(renameCampaign).not.toHaveBeenCalled();
  });

  it("sends the version it opened with and stays open on a conflict", async () => {
    const message = "This campaign was changed by someone else — refresh and try again";
    renameCampaign.mockRejectedValue(new ApiError(message, 409, "conflict", null));
    const { rerender, onClose } = await open();
    rerender({ ...campaign, name: "Theirs", version: 5 }); // a background refetch

    await userEvent.keyboard("Mine{Enter}");

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(renameCampaign.mock.calls[0][2]).toEqual({ expected_version: 4, name: "Mine" });
    expect(onClose).not.toHaveBeenCalled();
  });

  it("is offered to the roles that may edit the campaign", () => {
    expect(canRenameCampaign({ is_activated: false }, true, false)).toBe(true);
    expect(canRenameCampaign({ is_activated: true }, true, false)).toBe(false);
    expect(canRenameCampaign({ is_activated: true }, true, true)).toBe(true);
    expect(canRenameCampaign({ is_activated: false }, false, false)).toBe(false);
  });
});
