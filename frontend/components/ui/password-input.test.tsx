import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { Field } from "@/components/ui/field";
import { PasswordInput } from "@/components/ui/password-input";

it("shows and hides the password without submitting the form", async () => {
  const user = userEvent.setup();
  const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
  render(
    <form onSubmit={onSubmit}>
      <Field label="Password" error="Too short">
        <PasswordInput />
      </Field>
    </form>,
  );
  const input = screen.getByLabelText("Password");
  expect(input).toHaveAttribute("aria-invalid", "true");
  await user.type(input, "s3cret");
  expect(input).toHaveAttribute("type", "password");
  await user.click(screen.getByRole("button", { name: "Show password" }));
  expect(input).toHaveAttribute("type", "text");
  await user.click(screen.getByRole("button", { name: "Hide password" }));
  expect(input).toHaveAttribute("type", "password");
  expect(input).toHaveValue("s3cret");
  expect(onSubmit).not.toHaveBeenCalled();
});
