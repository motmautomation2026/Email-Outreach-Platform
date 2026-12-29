import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

const { apiRequest } = vi.hoisted(() => ({ apiRequest: vi.fn() }));
vi.mock("@/lib/api-client", async (original) => ({
  ...(await original<typeof import("@/lib/api-client")>()),
  apiRequest,
}));

import NotificationSettingsPage from "@/app/app/settings/notifications/page";

// As returned by GET /me/notifications/preferences (NotificationPreferencesOut).
const PREFS = {
  email_enabled: true,
  in_app_enabled: true,
  categories: {
    mailbox_health: true,
    campaign_status: true,
    replies: true,
    deliverability: true,
    team: true,
  },
};

it("loads the preferences and saves a change without losing the other categories", async () => {
  apiRequest.mockResolvedValue({ data: PREFS });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <NotificationSettingsPage />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("checkbox", { name: "Campaign Lifecycle" }));
  await user.click(screen.getByRole("button", { name: /save/i }));
  await waitFor(() => expect(apiRequest).toHaveBeenCalledTimes(2));
  const [path, init] = apiRequest.mock.calls[1];
  expect(path).toBe("/api/v1/me/notifications/preferences");
  expect(init.method).toBe("PATCH");
  expect(JSON.parse(init.body)).toEqual({
    ...PREFS,
    categories: { ...PREFS.categories, campaign_status: false },
  });
});
