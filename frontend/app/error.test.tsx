import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import AppError from "@/app/app/error";

it("offers to try the failed section again", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const reset = vi.fn();
  render(<AppError error={new Error("boom")} reset={reset} />);
  expect(screen.getByText("This section could not be shown.")).toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
  expect(reset).toHaveBeenCalled();
});
