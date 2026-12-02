"use client";

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  CustomFieldRows,
  customFieldsError,
  fieldsFromRows,
  rowsFromFields,
  sameFields,
  type CustomFieldRow,
} from "@/components/leads/custom-field-rows";
import { LeadProfileFields } from "@/components/leads/lead-profile-fields";
import { useToast } from "@/components/ui/toast";
import { ApiError } from "@/lib/api-client";
import { errorMessage } from "@/lib/errors";
import {
  emptyProfileValues,
  profilePayload,
  profileValuesFromLead,
  type LeadProfileFormValues,
} from "@/lib/lead-fields";
import { PHONE_INVALID_MESSAGE, formatPhone, phoneError } from "@/lib/phone";
import { addLeadListMember, createLead, listLeadLists, updateLead } from "@/lib/leads-api";
import { useWorkspace } from "@/lib/workspace-context";
import type { Lead } from "@/types/domain";

export const STALE_LEAD_MESSAGE =
  "This lead was changed by someone else. Reload to see the latest version.";

type AddLeadDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  // Pre-checks a list (e.g. opened from that list's own detail page) without
  // stopping the user from also adding the lead to other lists.
  defaultListId?: string;
  // Set -> edit mode: the same form prefilled, saved with PATCH + expected_version.
  lead?: Lead;
};

type FormState = {
  email: string;
  first_name: string;
  last_name: string;
  company: string;
  title: string;
  profile: LeadProfileFormValues;
  custom: CustomFieldRow[];
};

// Shown in international format; also the "unchanged" baseline in edit mode.
function initialPhone(lead?: Lead): string {
  return lead?.phone ? formatPhone(lead.phone) : "";
}

function emptyForm(lead?: Lead): FormState {
  if (lead) {
    return {
      email: lead.email,
      first_name: lead.first_name ?? "",
      last_name: lead.last_name ?? "",
      company: lead.company ?? "",
      title: lead.title ?? "",
      profile: { ...profileValuesFromLead(lead), phone: initialPhone(lead) },
      custom: rowsFromFields(lead.custom_fields),
    };
  }
  return {
    email: "",
    first_name: "",
    last_name: "",
    company: "",
    title: "",
    profile: emptyProfileValues,
    custom: [],
  };
}

export function AddLeadDialog({
  open,
  onOpenChange,
  defaultListId,
  lead,
}: AddLeadDialogProps) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { activeWorkspaceId } = useWorkspace();
  const [form, setForm] = useState<FormState>(() => emptyForm(lead));
  const [selectedListIds, setSelectedListIds] = useState<Set<string>>(
    () => new Set(defaultListId ? [defaultListId] : []),
  );
  const [error, setError] = useState<string | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  const [customError, setCustomError] = useState<string | null>(null);
  const [phoneFieldError, setPhoneFieldError] = useState<string | null>(null);
  const isEdit = Boolean(lead);

  // Re-prefill whenever the dialog opens or the lead reloads (e.g. after a 409).
  useEffect(() => {
    if (open && lead) setForm(emptyForm(lead));
  }, [open, lead]);

  const listsQuery = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "lead-lists", "picker"],
    queryFn: () => listLeadLists(activeWorkspaceId!, { limit: 100 }),
    enabled: Boolean(activeWorkspaceId) && open && !isEdit,
  });

  function reset() {
    setForm(emptyForm(lead));
    setSelectedListIds(new Set(defaultListId ? [defaultListId] : []));
    setError(null);
    setEmailError(null);
    setCustomError(null);
    setPhoneFieldError(null);
  }

  function close() {
    reset();
    onOpenChange(false);
  }

  const createMutation = useMutation({
    mutationFn: async () => {
      const fields = {
        first_name: form.first_name || null,
        last_name: form.last_name || null,
        company: form.company || null,
        title: form.title || null,
        ...profilePayload(form.profile),
      };
      const customFields = fieldsFromRows(form.custom);
      if (lead) {
        // An untouched phone is not sent, so a number saved before validation
        // existed never blocks editing the lead's other fields.
        const { phone, ...rest } = fields;
        // Email and custom fields only when changed, so an unchanged save never
        // touches them.
        return updateLead(activeWorkspaceId!, lead.id, {
          ...rest,
          ...(form.profile.phone === initialPhone(lead) ? {} : { phone }),
          ...(form.email.trim() !== lead.email ? { email: form.email } : {}),
          ...(sameFields(customFields, lead.custom_fields ?? {})
            ? {}
            : { custom_fields: customFields }),
          expected_version: lead.version,
        });
      }
      const created = await createLead(activeWorkspaceId!, {
        email: form.email,
        ...fields,
        custom_fields: customFields,
      });
      // A handful of lists at most, so N sequential API calls (not a bulk
      // endpoint) is fine here -- see bulk-add-to-list.ts for the version
      // used when adding many leads to a list at once.
      await Promise.all(
        [...selectedListIds].map((listId) =>
          addLeadListMember(activeWorkspaceId!, listId, created.id),
        ),
      );
      return created;
    },
    onSuccess: () => {
      if (lead) {
        queryClient.invalidateQueries({
          queryKey: ["workspace", activeWorkspaceId, "lead", lead.id],
        });
        toast("Lead updated");
      }
      queryClient.invalidateQueries({ queryKey: ["workspace", activeWorkspaceId, "leads"] });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead-lists"],
      });
      close();
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 422 && err.message === PHONE_INVALID_MESSAGE) {
        setPhoneFieldError(err.message);
      } else if (err instanceof ApiError && err.code === "version_conflict") {
        setError(STALE_LEAD_MESSAGE);
      } else if (
        err instanceof ApiError &&
        (err.code === "duplicate_lead" || (err.status === 422 && /^Email\b/.test(err.message)))
      ) {
        // shortcut: only email errors land on their field; other 422s name their
        // field in the message and show in the form alert. Map more if needed.
        setEmailError(err.message);
      } else {
        setError(errorMessage(err));
      }
    },
  });

  return (
    <Dialog
      open={open}
      onRequestClose={() => {
        if (!createMutation.isPending) close();
      }}
      title={isEdit ? "Edit lead" : "Add lead"}
      align="center"
      className="max-w-2xl"
      footer={
        <div className="flex justify-end gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={createMutation.isPending}
            onClick={close}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            form="add-lead-form"
            disabled={createMutation.isPending || !form.email}
          >
            {createMutation.isPending ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : null}
            {isEdit ? "Save changes" : "Create lead"}
          </Button>
        </div>
      }
    >
      <form
        id="add-lead-form"
        className="grid gap-4 p-4 md:grid-cols-2"
        onSubmit={(event) => {
          event.preventDefault();
          setError(null);
          setEmailError(null);
          const invalid = customFieldsError(form.custom);
          setCustomError(invalid);
          const badPhone =
            isEdit && form.profile.phone === initialPhone(lead)
              ? null
              : phoneError(form.profile.phone);
          setPhoneFieldError(badPhone);
          if (!invalid && !badPhone) createMutation.mutate();
        }}
      >
        {error ? (
          <div className="md:col-span-2">
            <Alert>{error}</Alert>
          </div>
        ) : null}
        <Field
          id="add-lead-email"
          label="Email"
          required
          error={emailError ?? undefined}
          className="md:col-span-2"
        >
          <Input
            value={form.email}
            onChange={(event) => setForm({ ...form, email: event.target.value })}
            disabled={createMutation.isPending}
            required
            type="email"
            autoFocus
          />
        </Field>
        {isEdit ? (
          <p className="-mt-2 text-xs text-slate-500 md:col-span-2">
            Campaigns this lead is already in keep the email and details captured when
            the lead was added to them.
          </p>
        ) : null}
        <Field id="add-lead-first-name" label="First name">
          <Input
            value={form.first_name}
            onChange={(event) => setForm({ ...form, first_name: event.target.value })}
            disabled={createMutation.isPending}
          />
        </Field>
        <Field id="add-lead-last-name" label="Last name">
          <Input
            value={form.last_name}
            onChange={(event) => setForm({ ...form, last_name: event.target.value })}
            disabled={createMutation.isPending}
          />
        </Field>
        <Field id="add-lead-company" label="Company">
          <Input
            value={form.company}
            onChange={(event) => setForm({ ...form, company: event.target.value })}
            disabled={createMutation.isPending}
          />
        </Field>
        <Field id="add-lead-title" label="Job title">
          <Input
            value={form.title}
            onChange={(event) => setForm({ ...form, title: event.target.value })}
            disabled={createMutation.isPending}
          />
        </Field>

        <div className="md:col-span-2 border-t border-slate-200 pt-4">
          <LeadProfileFields
            idPrefix="add-lead"
            values={form.profile}
            onChange={(key, value) =>
              setForm((current) => ({
                ...current,
                profile: { ...current.profile, [key]: value },
              }))
            }
            disabled={createMutation.isPending}
            errors={{ phone: phoneFieldError }}
            collapsible={false}
          />
        </div>

        <div className="md:col-span-2 border-t border-slate-200 pt-4">
          <CustomFieldRows
            rows={form.custom}
            onChange={(custom) => setForm((current) => ({ ...current, custom }))}
            disabled={createMutation.isPending}
            error={customError}
          />
        </div>

        {isEdit ? null : (
          <fieldset className="md:col-span-2 border-t border-slate-200 pt-4">
            <legend className="text-sm font-medium text-slate-700">
              Add to list{listsQuery.data?.items.length ? "(s)" : ""}
            </legend>
            {listsQuery.data?.items.length ? (
              <div className="mt-2 flex flex-wrap gap-3">
                {listsQuery.data.items.map((list) => (
                  <label
                    key={list.id}
                    className="flex items-center gap-2 rounded-md border border-slate-200 px-3 py-1.5 text-sm text-slate-700"
                  >
                    <input
                      type="checkbox"
                      checked={selectedListIds.has(list.id)}
                      disabled={createMutation.isPending}
                      onChange={(event) =>
                        setSelectedListIds((current) => {
                          const next = new Set(current);
                          if (event.target.checked) next.add(list.id);
                          else next.delete(list.id);
                          return next;
                        })
                      }
                      className="h-4 w-4 rounded border-slate-300 text-brand-600"
                    />
                    {list.name}
                  </label>
                ))}
              </div>
            ) : (
              <p className="mt-2 text-sm text-slate-500">
                No lists yet. You can add this lead to a list later.
              </p>
            )}
          </fieldset>
        )}
      </form>
    </Dialog>
  );
}
