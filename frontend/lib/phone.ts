// "max" metadata checks exact digit patterns, like the backend's phonenumbers
// library, so the form and the server agree on which numbers are valid.
import { isValidPhoneNumber, parsePhoneNumberFromString } from "libphonenumber-js/max";

// Mirrors backend LEADS_DEFAULT_PHONE_REGION (app/core/config.py). Change both
// together; the server stays the authority and rejects anything this misses.
export const DEFAULT_PHONE_REGION = "IN";

export const PHONE_INVALID_MESSAGE =
  "Enter a valid phone number, e.g. 98765 43210 or +44 20 7946 0958";

// Blank is allowed: phone is optional.
export function phoneError(value: string): string | null {
  const raw = value.trim();
  return raw === "" || isValidPhoneNumber(raw, DEFAULT_PHONE_REGION) ? null : PHONE_INVALID_MESSAGE;
}

// Stored numbers are E.164; older free-form values that aren't valid numbers
// are shown exactly as stored.
export function formatPhone(value: string): string {
  const parsed = parsePhoneNumberFromString(value, DEFAULT_PHONE_REGION);
  return parsed?.isValid() ? parsed.formatInternational() : value;
}
