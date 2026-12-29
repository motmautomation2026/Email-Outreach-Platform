"use client";

import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Columns3, Users } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DropdownMenu } from "@/components/ui/dropdown-menu";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { SelectionBar } from "@/components/ui/selection-bar";
import { StatusBadge, type Tone } from "@/components/ui/status-badge";
import { useToast } from "@/components/ui/toast";
import { TypeToConfirmDialog } from "@/components/ui/type-to-confirm-dialog";
import { ApiError } from "@/lib/api-client";
import { leadDeletePhrase, summarizeLeadDelete } from "@/lib/bulk-summary";
import {
  getCampaignLeadsSheet,
  refreshCampaignLeadData,
  removeCampaignLeads,
  updateCampaignLead,
} from "@/lib/campaigns-api";
import { bulkDeleteLeads } from "@/lib/erasure-api";
import { canEraseData } from "@/lib/permissions";
import { listTeamMembers } from "@/lib/team-api";
import { useSelection } from "@/lib/use-selection";
import { useWorkspace } from "@/lib/workspace-context";
import type {
  CampaignLeadStatus,
  CampaignLeadsSheet,
  CampaignLeadsSheetRow,
  CampaignLeadsSheetSort,
  CampaignLeadsSheetView,
  LeadBulkDeleteResult,
} from "@/types/domain";

const PAGE_SIZE = 50;

// Plain words, each with a one-line explanation shown on hover (I-93).
const STATUS: Record<CampaignLeadStatus, { label: string; tone: Tone; hint: string }> = {
  WILL_SEND: {
    label: "Will send",
    tone: "brand",
    hint: "Gets the next email when the campaign runs.",
  },
  SENT: {
    label: "Sent",
    tone: "success",
    hint: "Has been emailed. Follow-ups continue unless they reply.",
  },
  REPLIED: { label: "Replied", tone: "success", hint: "Replied, so gets no more emails." },
  BOUNCED: {
    label: "Bounced",
    tone: "danger",
    hint: "The email could not be delivered, so no more are sent.",
  },
  UNSUBSCRIBED: {
    label: "Unsubscribed",
    tone: "warning",
    hint: "Unsubscribed or blocked. Never emailed again.",
  },
  EXCLUDED: {
    label: "Not added",
    tone: "muted",
    hint: "Left out when the leads were checked, for the reason shown.",
  },
  REMOVED: {
    label: "Removed",
    tone: "neutral",
    hint: "No longer in this campaign. The lead stays in your workspace.",
  },
  DELETED: {
    label: "Deleted",
    tone: "neutral",
    hint: "Erased from Outly everywhere. Nothing is sent.",
  },
};

const VIEW_STATUSES: Record<Exclude<CampaignLeadsSheetView, "all">, CampaignLeadStatus[]> = {
  current: ["WILL_SEND", "SENT", "REPLIED", "BOUNCED", "UNSUBSCRIBED"],
  removed: ["REMOVED", "DELETED"],
  excluded: ["EXCLUDED"],
};

const REMOVAL_REASON: Record<string, string> = {
  removed: "Removed from this campaign",
  archived: "Archived after it was added",
  deleted: "Deleted from Outly",
};

type View = Exclude<CampaignLeadsSheetView, "all">;

type Column = {
  key: string;
  label: string;
  sort?: CampaignLeadsSheetSort;
  editable?: boolean;
  // Off until turned on in Columns (default: email, name, company, status, source, added).
  hiddenByDefault?: boolean;
  get: (row: CampaignLeadsSheetRow) => unknown;
  render?: (row: CampaignLeadsSheetRow) => ReactNode;
};

function StatusCell({ row }: { row: CampaignLeadsSheetRow }) {
  const meta = STATUS[row.status];
  return (
    <span className="whitespace-nowrap">
      <span title={meta.hint}>
        <StatusBadge tone={meta.tone}>{meta.label}</StatusBadge>
      </span>
      {row.exclusion_reason ? (
        <span className="ml-1.5 text-xs text-slate-500">
          {row.exclusion_reason.replace(/_/g, " ")}
        </span>
      ) : null}
      {row.bounce_recipient_unclear ? (
        <span
          className="ml-1.5"
          title="An email copied to others bounced and the bounce didn't say for whom, so this lead's sequence was stopped. Check the lead's address before adding them again."
        >
          <StatusBadge tone="warning">Bounce, recipient unclear</StatusBadge>
        </span>
      ) : null}
    </span>
  );
}

const BASE_COLUMNS: Column[] = [
  {
    key: "first_name",
    label: "First name",
    sort: "first_name",
    editable: true,
    get: (r) => r.first_name,
  },
  {
    key: "last_name",
    label: "Last name",
    sort: "last_name",
    editable: true,
    get: (r) => r.last_name,
  },
  {
    key: "company",
    label: "Company",
    sort: "company",
    editable: true,
    get: (r) => r.company,
  },
  {
    key: "status",
    label: "Status",
    sort: "status",
    get: (r) => STATUS[r.status].label,
    render: (r) => <StatusCell row={r} />,
  },
  {
    key: "phone",
    label: "Phone",
    editable: true,
    hiddenByDefault: true,
    get: (r) => r.phone,
  },
];

function errorMessage(error: unknown) {
  return error instanceof ApiError
    ? error.message
    : "We couldn't save that change. Please try again.";
}

function formatDate(value: string | null) {
  return value ? new Date(value).toLocaleString() : "";
}

// The payload that changes one cell: a lead field, or one key of custom_fields.
function patchFor(row: CampaignLeadsSheetRow, key: string, value: string) {
  const cleaned = value.trim() === "" ? null : value.trim();
  if (key.startsWith("custom.")) {
    const name = key.slice("custom.".length);
    const custom = { ...row.custom_fields };
    if (cleaned === null) delete custom[name];
    else custom[name] = cleaned;
    return { custom_fields: custom };
  }
  return { [key]: cleaned };
}

function withValue(
  row: CampaignLeadsSheetRow,
  key: string,
  value: string,
): CampaignLeadsSheetRow {
  const cleaned = value.trim() === "" ? null : value.trim();
  if (key.startsWith("custom.")) {
    const patch = patchFor(row, key, value) as {
      custom_fields: Record<string, unknown>;
    };
    return {
      ...row,
      custom_fields: patch.custom_fields,
      values: { ...row.values, [key]: cleaned },
    };
  }
  if (key in row) return { ...row, [key]: cleaned };
  return { ...row, values: { ...row.values, [key]: cleaned } };
}

function EditableCell({
  value,
  editable,
  label,
  onSave,
}: {
  value: unknown;
  editable: boolean;
  label: string;
  onSave: (next: string) => void;
}) {
  const text = value === null || value === undefined ? "" : String(value);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(text);
  const cancelled = useRef(false);

  if (!editable) return <span className="block truncate">{text}</span>;
  if (!editing) {
    return (
      <button
        type="button"
        className="block w-full truncate rounded px-1 text-left hover:bg-brand-50 focus:bg-brand-50 focus:outline-none"
        aria-label={`Edit ${label}`}
        onClick={() => {
          cancelled.current = false;
          setDraft(text);
          setEditing(true);
        }}
      >
        {text || <span className="text-slate-300">—</span>}
      </button>
    );
  }
  const commit = () => {
    setEditing(false);
    if (!cancelled.current && draft.trim() !== text.trim()) onSave(draft);
  };
  return (
    <Input
      autoFocus
      aria-label={label}
      className="h-8 px-2 text-sm"
      value={draft}
      onChange={(event) => setDraft(event.target.value)}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === "Enter") commit();
        if (event.key === "Escape") {
          cancelled.current = true;
          setEditing(false);
        }
      }}
    />
  );
}

export function CampaignLeadsSheet({
  workspaceId,
  campaignId,
}: {
  workspaceId: string;
  campaignId: string;
}) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { activeWorkspace } = useWorkspace();
  const mayDelete = canEraseData(activeWorkspace?.role_code);
  const selection = useSelection();

  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [view, setView] = useState<View>("current");
  const [status, setStatus] = useState<CampaignLeadStatus | "">("");
  const [sourceId, setSourceId] = useState("");
  const [sort, setSort] = useState<CampaignLeadsSheetSort>("added_at");
  const [direction, setDirection] = useState<"asc" | "desc">("asc");
  const [offset, setOffset] = useState(0);
  // Columns the user turned on or off, over each column's default.
  const [shown, setShown] = useState<Record<string, boolean>>({});
  const [columnsOpen, setColumnsOpen] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [deletePreview, setDeletePreview] =
    useState<LeadBulkDeleteResult | null>(null);

  // Typing settles before the server is asked.
  useEffect(() => {
    const timer = setTimeout(() => setQ(search), 300);
    return () => clearTimeout(timer);
  }, [search]);
  // A filter change starts at the first page and drops a selection the user can't see.
  const { clear } = selection;
  useEffect(() => {
    setOffset(0);
    clear();
  }, [q, view, status, sourceId, sort, direction, clear]);
  // A status from another view would match nothing.
  useEffect(() => setStatus(""), [view]);

  const params = {
    q,
    view,
    status: status || undefined,
    source_id: sourceId || undefined,
    sort,
    direction,
    limit: PAGE_SIZE,
    offset,
  };
  const sheetKey = [
    "workspace",
    workspaceId,
    "campaigns",
    campaignId,
    "leads-sheet",
  ];
  const queryKey = [...sheetKey, params];
  const sheetQuery = useQuery({
    queryKey,
    queryFn: () => getCampaignLeadsSheet(workspaceId, campaignId, params),
    placeholderData: keepPreviousData,
  });
  const sheet = sheetQuery.data;
  const removedView = view === "removed";
  const membersQuery = useQuery({
    queryKey: ["workspace", workspaceId, "team", "members"],
    queryFn: () => listTeamMembers(workspaceId),
    enabled: removedView,
  });
  const memberName = useMemo(() => {
    const names = new Map<string, string>();
    for (const m of membersQuery.data ?? [])
      names.set(m.user_id, m.display_name || m.email || "A teammate");
    return names;
  }, [membersQuery.data]);

  const columns: Column[] = useMemo(
    () => [
      ...BASE_COLUMNS,
      ...(sheet?.columns ?? []).map((c) => ({
        key: c.key,
        label: c.label,
        editable: true,
        hiddenByDefault: true,
        get: (r: CampaignLeadsSheetRow) => r.values[c.key],
      })),
      {
        key: "source",
        label: "Source",
        get: (r) => r.source ?? "Selected individually",
      },
      {
        key: "added_at",
        label: "Added",
        sort: "added_at",
        get: (r) => formatDate(r.added_at),
      },
      {
        key: "last_activity",
        label: "Last activity",
        sort: "last_activity",
        hiddenByDefault: true,
        get: (r) => formatDate(r.last_activity_at),
      },
      ...(removedView
        ? [
            {
              key: "removed_by",
              label: "Removed by",
              get: (r: CampaignLeadsSheetRow) =>
                r.removed_by
                  ? (memberName.get(r.removed_by) ?? "A teammate")
                  : "",
            },
            {
              key: "removed_at",
              label: "When",
              get: (r: CampaignLeadsSheetRow) => formatDate(r.removed_at),
            },
            {
              key: "removal_reason",
              label: "Why",
              get: (r: CampaignLeadsSheetRow) =>
                r.removal_reason ? REMOVAL_REASON[r.removal_reason] : "",
            },
          ]
        : []),
    ],
    [sheet?.columns, removedView, memberName],
  );
  const isShown = (c: Column) => shown[c.key] ?? !c.hiddenByDefault;
  const visible = columns.filter(isShown);

  const editMutation = useMutation({
    mutationFn: ({
      row,
      key,
      value,
    }: {
      row: CampaignLeadsSheetRow;
      key: string;
      value: string;
    }) =>
      updateCampaignLead(workspaceId, campaignId, row.lead_id, {
        ...patchFor(row, key, value),
        expected_version: row.lead_version,
      }),
    onMutate: async ({ row, key, value }) => {
      await queryClient.cancelQueries({ queryKey });
      const previous = queryClient.getQueryData<CampaignLeadsSheet>(queryKey);
      queryClient.setQueryData<CampaignLeadsSheet>(queryKey, (current) =>
        current
          ? {
              ...current,
              rows: current.rows.map((r) =>
                r.lead_id === row.lead_id ? withValue(r, key, value) : r,
              ),
            }
          : current,
      );
      return { previous };
    },
    onError: (error, _vars, context) => {
      if (context?.previous)
        queryClient.setQueryData(queryKey, context.previous);
      toast(errorMessage(error), "error");
      // A 409 means the lead changed elsewhere: refetch so lead_version is fresh.
      queryClient.invalidateQueries({ queryKey });
    },
    onSuccess: (lead) => {
      queryClient.setQueryData<CampaignLeadsSheet>(queryKey, (current) =>
        current
          ? {
              ...current,
              rows: current.rows.map((r) =>
                r.lead_id === lead.id
                  ? { ...r, lead_version: lead.version }
                  : r,
              ),
            }
          : current,
      );
      queryClient.invalidateQueries({
        queryKey: ["workspace", workspaceId, "leads"],
      });
    },
  });

  const refresh = () => {
    selection.clear();
    queryClient.invalidateQueries({ queryKey: sheetKey });
    queryClient.invalidateQueries({
      queryKey: ["workspace", workspaceId, "leads"],
    });
  };
  const selectedIds = Array.from(selection.selected);

  const removeMutation = useMutation({
    mutationFn: () => removeCampaignLeads(workspaceId, campaignId, selectedIds),
    onSuccess: (result) => {
      setConfirmRemove(false);
      toast(
        `Removing ${result.removing} lead${result.removing === 1 ? "" : "s"} from the campaign` +
          (result.skipped
            ? `; ${result.skipped} already removed or not enrolled.`
            : "."),
      );
      refresh();
      // The worker stops them in a few seconds.
      setTimeout(
        () => queryClient.invalidateQueries({ queryKey: sheetKey }),
        4000,
      );
    },
    onError: (error) => {
      setConfirmRemove(false);
      toast(errorMessage(error), "error");
    },
  });
  const refreshDataMutation = useMutation({
    mutationFn: () => refreshCampaignLeadData(workspaceId, campaignId),
    onSuccess: () =>
      toast(
        "Refreshing lead data. Emails that are not sent yet will use the current values; sent emails stay as they are.",
      ),
    onError: (error) => toast(errorMessage(error), "error"),
  });
  const deletePreviewMutation = useMutation({
    mutationFn: () =>
      bulkDeleteLeads(workspaceId, { ids: selectedIds }, { dryRun: true }),
    onSuccess: setDeletePreview,
    onError: (error) => toast(errorMessage(error), "error"),
  });
  const deleteMutation = useMutation({
    mutationFn: () => {
      const count = deletePreview?.matched ?? 0;
      return bulkDeleteLeads(
        workspaceId,
        { ids: selectedIds },
        { confirm: leadDeletePhrase(count), expectedCount: count },
      );
    },
    onSuccess: (result) => {
      setDeletePreview(null);
      toast(
        summarizeLeadDelete(result),
        result.skipped > 0 ? "error" : undefined,
      );
      refresh();
    },
    onError: (error) => {
      toast(errorMessage(error), "error");
      if (error instanceof ApiError && error.code === "count_changed")
        deletePreviewMutation.mutate();
    },
  });

  const counts = sheet?.counts;
  const inCampaign = counts
    ? counts.will_send + counts.sent + counts.replied + counts.bounced + counts.unsubscribed
    : 0;
  const gone = counts ? counts.removed + counts.deleted : 0;
  const clearFilters = () => {
    setSearch("");
    setQ("");
    setStatus("");
    setSourceId("");
  };

  const rows = sheet?.rows ?? [];
  const selectable = rows.filter((r) => !r.erased);
  const pageSelected =
    selectable.length > 0 &&
    selectable.every((r) => selection.selected.has(r.lead_id));
  const toggleSort = (key: CampaignLeadsSheetSort) => {
    if (sort === key) setDirection(direction === "asc" ? "desc" : "asc");
    else {
      setSort(key);
      setDirection("asc");
    }
  };

  return (
    <section className="space-y-3" aria-label="Campaign leads">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h3 className="text-base font-semibold text-slate-900">
            Leads in this campaign
          </h3>
          <p className="text-sm text-slate-500">
            Every lead, what will happen to it, and its values in the emails.
          </p>
        </div>
        {sheet?.can_refresh ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={refreshDataMutation.isPending}
            title="Use the leads' current values in every email that is not sent yet"
            onClick={() => refreshDataMutation.mutate()}
          >
            Refresh lead data
          </Button>
        ) : null}
      </div>

      <SegmentedControl<View>
        label="Which leads"
        variant="underline"
        value={view}
        onChange={setView}
        options={[
          { value: "current", label: "In campaign", count: sheet ? inCampaign : undefined },
          { value: "removed", label: "Removed & deleted", count: sheet ? gone : undefined },
          { value: "excluded", label: "Not added", count: sheet?.counts.excluded },
        ]}
      />

      {view === "current" && sheet && gone > 0 && gone >= inCampaign ? (
        <Alert variant="info">
          <span className="flex flex-wrap items-center justify-between gap-2">
            <span>
              {gone} lead{gone === 1 ? " was" : "s were"} removed or deleted from this
              campaign, so {gone === 1 ? "it isn't" : "they aren't"} listed here.
            </span>
            <Button type="button" size="sm" variant="outline" onClick={() => setView("removed")}>
              Show them
            </Button>
          </span>
        </Alert>
      ) : null}

      {(sheet?.empty_variables ?? []).map((issue) => (
        <Alert
          key={issue.message}
          variant={issue.requires_confirmation ? "error" : "warning"}
        >
          {issue.message}
        </Alert>
      ))}

      {sheet && !sheet.editable && sheet.read_only_reason ? (
        <Alert variant="info">{sheet.read_only_reason}</Alert>
      ) : null}

      <div className="flex flex-wrap items-center gap-2">
        <Input
          aria-label="Search leads"
          placeholder="Search email, name or company"
          className="w-64"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        <Select
          aria-label="Filter by status"
          className="w-44"
          value={status}
          onChange={(event) =>
            setStatus(event.target.value as CampaignLeadStatus | "")
          }
        >
          <option value="">All statuses</option>
          {VIEW_STATUSES[view].map((key) => (
            <option key={key} value={key}>
              {STATUS[key].label}
            </option>
          ))}
        </Select>
        <Select
          aria-label="Filter by source"
          className="w-48"
          value={sourceId}
          onChange={(event) => setSourceId(event.target.value)}
        >
          <option value="">All sources</option>
          {(sheet?.sources ?? []).map((source) => (
            <option key={source.id} value={source.id}>
              {source.name}
            </option>
          ))}
        </Select>
        <div className="relative">
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-expanded={columnsOpen}
            onClick={() => setColumnsOpen(!columnsOpen)}
          >
            <Columns3 className="mr-1.5 h-4 w-4" aria-hidden="true" />
            Columns
          </Button>
          {columnsOpen ? (
            <div className="absolute right-0 z-20 mt-1 w-56 rounded-lg border border-slate-200 bg-white p-2 shadow-lg">
              {columns.map((column) => (
                <label
                  key={column.key}
                  className="flex items-center gap-2 rounded px-2 py-1 text-sm hover:bg-slate-50"
                >
                  <input
                    type="checkbox"
                    checked={isShown(column)}
                    onChange={() =>
                      setShown({ ...shown, [column.key]: !isShown(column) })
                    }
                  />
                  {column.label}
                </label>
              ))}
            </div>
          ) : null}
        </div>
      </div>

      <SelectionBar count={selection.count} onClear={selection.clear}>
        {sheet?.can_remove && view === "current" ? (
          <Button type="button" size="sm" onClick={() => setConfirmRemove(true)}>
            Remove from campaign
          </Button>
        ) : null}
        {mayDelete ? (
          // Deleting erases the lead everywhere, so it is kept out of the way (I-93).
          <DropdownMenu
            label="More actions for selected leads"
            trigger={<span className="px-2 text-sm font-medium">More</span>}
            items={[
              {
                label: "Delete permanently",
                tone: "danger",
                disabled: deletePreviewMutation.isPending,
                onSelect: () => deletePreviewMutation.mutate(),
              },
            ]}
          />
        ) : null}
      </SelectionBar>

      {sheetQuery.isError ? (
        <Alert variant="error">{errorMessage(sheetQuery.error)}</Alert>
      ) : (
        <div className="max-h-[70vh] overflow-auto rounded-xl border border-slate-200 bg-white shadow-card">
          <table className="min-w-full border-separate border-spacing-0 text-sm">
            <thead className="sticky top-0 z-10 bg-slate-50 text-xs font-medium text-slate-500">
              <tr>
                <th className="sticky left-0 z-20 w-10 border-b border-slate-200 bg-slate-50 px-3 py-2">
                  <input
                    type="checkbox"
                    aria-label="Select all on this page"
                    checked={pageSelected}
                    onChange={() =>
                      pageSelected
                        ? selection.clear()
                        : selection.setAll(selectable.map((r) => r.lead_id))
                    }
                  />
                </th>
                <th className="sticky left-10 z-20 border-b border-slate-200 bg-slate-50 px-3 py-2 text-left">
                  <SortHeader
                    label="Email"
                    active={sort === "email"}
                    direction={direction}
                    onClick={() => toggleSort("email")}
                  />
                </th>
                {visible.map((column) => (
                  <th
                    key={column.key}
                    className="whitespace-nowrap border-b border-slate-200 px-3 py-2 text-left"
                  >
                    {column.sort ? (
                      <SortHeader
                        label={column.label}
                        active={sort === column.sort}
                        direction={direction}
                        onClick={() => toggleSort(column.sort!)}
                      />
                    ) : (
                      column.label
                    )}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={visible.length + 2} className="p-3">
                    {sheetQuery.isLoading ? (
                      <p className="py-8 text-center text-slate-500">Loading leads…</p>
                    ) : (
                      <SheetEmpty
                        view={view}
                        filtered={Boolean(q || status || sourceId)}
                        counts={sheet?.counts}
                        onClear={clearFilters}
                        onShowRemoved={() => setView("removed")}
                      />
                    )}
                  </td>
                </tr>
              ) : (
                rows.map((row) => {
                  const rowEditable =
                    Boolean(sheet?.editable) &&
                    !row.erased &&
                    row.status !== "REMOVED" &&
                    row.status !== "DELETED";
                  return (
                    <tr key={row.lead_id} className="group">
                      <td className="sticky left-0 border-b border-slate-100 bg-white px-3 py-1.5 group-hover:bg-slate-50">
                        <input
                          type="checkbox"
                          aria-label={`Select ${row.email}`}
                          disabled={row.erased}
                          checked={selection.selected.has(row.lead_id)}
                          onChange={() => selection.toggle(row.lead_id)}
                        />
                      </td>
                      <td className="sticky left-10 max-w-[16rem] truncate border-b border-slate-100 bg-white px-3 py-1.5 font-medium text-slate-900 group-hover:bg-slate-50">
                        {row.erased ? "Deleted lead" : row.email}
                      </td>
                      {visible.map((column) => (
                        <td
                          key={column.key}
                          className="max-w-[14rem] border-b border-slate-100 px-3 py-1.5 text-slate-700"
                        >
                          {column.render ? (
                            column.render(row)
                          ) : (
                            <EditableCell
                              value={column.get(row)}
                              label={`${column.label} for ${row.email}`}
                              editable={rowEditable && Boolean(column.editable)}
                              onSave={(value) =>
                                editMutation.mutate({
                                  row,
                                  key: column.key,
                                  value,
                                })
                              }
                            />
                          )}
                        </td>
                      ))}
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}

      {sheet && sheet.total > 0 ? (
        <div className="flex items-center justify-between text-sm text-slate-500">
          <span>
            {sheet.offset + 1}–{sheet.offset + rows.length} of {sheet.total}
          </span>
          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              Previous
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={offset + PAGE_SIZE >= sheet.total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              Next
            </Button>
          </div>
        </div>
      ) : null}

      <ConfirmDialog
        open={confirmRemove}
        title={`Remove ${selection.count} lead${selection.count === 1 ? "" : "s"} from this campaign?`}
        description="Their unsent emails are cancelled. Emails already sent stay sent, and the leads stay in your workspace."
        confirmLabel="Remove from campaign"
        tone="danger"
        loading={removeMutation.isPending}
        onCancel={() => setConfirmRemove(false)}
        onConfirm={() => removeMutation.mutate()}
      />
      <TypeToConfirmDialog
        open={deletePreview !== null}
        title={`Delete ${deletePreview?.matched ?? 0} lead${deletePreview?.matched === 1 ? "" : "s"} permanently?`}
        description={
          <>
            {deletePreview && deletePreview.in_active_campaigns > 0 ? (
              <span className="mb-2 block font-semibold text-red-700">
                {deletePreview.in_active_campaigns} lead
                {deletePreview.in_active_campaigns === 1 ? " is" : "s are"} in
                active campaigns; their unsent emails will be cancelled.
              </span>
            ) : null}
            This erases the lead from Outly everywhere, including other campaigns
            and lists. It can&apos;t be undone.
          </>
        }
        phrase={leadDeletePhrase(deletePreview?.matched ?? 0)}
        confirmLabel="Delete permanently"
        loading={deleteMutation.isPending}
        onCancel={() => setDeletePreview(null)}
        onConfirm={() => deleteMutation.mutate()}
      />
    </section>
  );
}

function SheetEmpty({
  view,
  filtered,
  counts,
  onClear,
  onShowRemoved,
}: {
  view: View;
  filtered: boolean;
  counts: CampaignLeadsSheet["counts"] | undefined;
  onClear: () => void;
  onShowRemoved: () => void;
}) {
  if (filtered) {
    return (
      <EmptyState
        className="min-h-0 border-0"
        title="No leads match your search or filters."
        action={
          <Button type="button" size="sm" variant="outline" onClick={onClear}>
            Clear filters
          </Button>
        }
      />
    );
  }
  if (view === "removed") {
    return (
      <EmptyState
        className="min-h-0 border-0"
        title="No one has been removed or deleted"
        description="Leads you remove from this campaign, or delete from Outly, are listed here with who did it and when."
      />
    );
  }
  if (view === "excluded") {
    return (
      <EmptyState
        className="min-h-0 border-0"
        title="Everyone was added"
        description="No lead was left out when the leads were checked."
      />
    );
  }
  const gone = counts ? counts.removed + counts.deleted : 0;
  if (!counts || counts.total === 0) {
    return (
      <EmptyState
        className="min-h-0 border-0"
        icon={<Users aria-hidden="true" />}
        title="No leads in this campaign yet"
        description="Choose a list or leads, or upload a CSV, on this page. They appear here once they are checked."
      />
    );
  }
  return (
    <EmptyState
      className="min-h-0 border-0"
      title="No one in this campaign will be emailed"
      description={`All ${counts.total} leads were removed, deleted or not added.`}
      action={
        gone > 0 ? (
          <Button type="button" size="sm" variant="outline" onClick={onShowRemoved}>
            Show removed & deleted
          </Button>
        ) : undefined
      }
    />
  );
}

function SortHeader({
  label,
  active,
  direction,
  onClick,
}: {
  label: string;
  active: boolean;
  direction: "asc" | "desc";
  onClick: () => void;
}) {
  const Icon = direction === "asc" ? ArrowUp : ArrowDown;
  return (
    <button
      type="button"
      className="inline-flex items-center gap-1 hover:text-slate-900"
      onClick={onClick}
      aria-label={`Sort by ${label}`}
    >
      {label}
      {active ? <Icon className="h-3 w-3" aria-hidden="true" /> : null}
    </button>
  );
}
