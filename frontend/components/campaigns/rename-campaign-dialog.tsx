"use client";

import { type FormEvent, useEffect, useId, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { renameCampaign } from "@/lib/campaigns-api";
import { errorMessage } from "@/lib/errors";
import type { CampaignListItem } from "@/types/domain";

// Same rule as editing: drafts by editors, activated campaigns by roles that may
// execute campaigns. UX only; the server enforces it.
export function canRenameCampaign(
  campaign: Pick<CampaignListItem, "is_activated">,
  mayDraft: boolean,
  mayExecute: boolean,
): boolean {
  return campaign.is_activated ? mayExecute : mayDraft;
}

/** Mount it only while open: it keeps the name and version the person was looking at,
 * so a change made meanwhile is a conflict, not an overwrite. */
export function RenameCampaignDialog({
  workspaceId,
  campaign,
  onClose,
}: {
  workspaceId: string;
  campaign: Pick<CampaignListItem, "id" | "name" | "version">;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const [opened] = useState(campaign);
  const [name, setName] = useState(campaign.name);
  const [error, setError] = useState<string>();
  const formId = useId();
  const formRef = useRef<HTMLFormElement>(null);

  // After the dialog has focused its own panel.
  useEffect(() => {
    const timer = setTimeout(() => {
      const input = formRef.current?.querySelector("input");
      input?.focus();
      input?.select();
    });
    return () => clearTimeout(timer);
  }, []);

  // The name is shown all over the workspace: list, header, dashboard, inbox, leads.
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId] });

  const mutation = useMutation({
    mutationFn: (newName: string) =>
      renameCampaign(workspaceId, opened.id, { expected_version: opened.version, name: newName }),
    onSuccess: () => {
      void refresh();
      toast("Campaign renamed");
      onClose();
    },
    onError: (err) => {
      setError(errorMessage(err));
      void refresh(); // a stale version means the screen is behind: reload it
    },
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    if (mutation.isPending) return;
    const trimmed = name.trim();
    if (!trimmed) return setError("Enter a campaign name.");
    if ([...trimmed].length > 200) return setError("Use 200 characters or fewer.");
    setError(undefined);
    mutation.mutate(trimmed);
  }

  const close = () => {
    if (!mutation.isPending) onClose();
  };

  return (
    <Dialog
      open
      onRequestClose={close}
      title="Rename campaign"
      align="center"
      className="max-w-md rounded-xl"
      footer={
        <div className="flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={close} disabled={mutation.isPending}>
            Cancel
          </Button>
          <Button type="submit" form={formId} loading={mutation.isPending}>
            Save
          </Button>
        </div>
      }
    >
      <form id={formId} ref={formRef} onSubmit={submit} className="px-4 py-4">
        <Field label="Campaign name" required error={error}>
          <Input
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              setError(undefined);
            }}
            autoComplete="off"
          />
        </Field>
      </form>
    </Dialog>
  );
}
