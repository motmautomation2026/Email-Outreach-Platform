"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Columns3 } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { SelectionBar } from "@/components/ui/selection-bar";
import { StatusBadge, type Tone } from "@/components/ui/status-badge";
import { useToast } from "@/components/ui/toast";
import { TypeToConfirmDialog } from "@/components/ui/type-to-confirm-dialog";
import { ApiError } from "@/lib/api-client";
import { leadDeletePhrase, summarizeLeadDelete } from "@/lib/bulk-summary";
import {
  getCampaignLeadsSheet,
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
  LeadBulkDeleteResult,
} from "@/types/domain";

const PAGE_SIZE = 50;

const STATUS: Record<CampaignLeadStatus, { label: string; tone: Tone }> = {
  WILL_SEND: { label: "Will send", tone: "brand" },
  SENT: { label: "Sent", tone: "success" },
  REPLIED: { label: "Replied", tone: "success" },
  BOUNCED: { label: "Bounced", tone: "danger" },
  UNSUBSCRIBED: { label: "Unsubscribed", tone: "warning" },
  EXCLUDED: { label: "Excluded", tone: "muted" },
  REMOVED: { label: "Removed", tone: "neutral" },
};

const COUNT_TILES: {
  key: keyof CampaignLeadsSheet["counts"];
  label: string;
  status?: CampaignLeadStatus;
}[] = [
  { key: "total", label: "Total" },
  { key: "will_send", label: "Will send", status: "WILL_SEND" },
  { key: "sent", label: "Sent", status: "SENT" },
  { key: "replied", label: "Replied", status: "REPLIED" },
  { key: "excluded", label: "Excluded", status: "EXCLUDED" },
  { key: "removed", label: "Removed", status: "REMOVED" },
];

type Column = {
  key: string;
  label: string;
  sort?: CampaignLeadsSheetSort;
  editable?: boolean;
  get: (row: CampaignLeadsSheetRow) => unknown;
};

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
  { key: "phone", label: "Phone", editable: true, get: (r) => r.phone },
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
  const [status, setStatus] = useState<CampaignLeadStatus | "">("");
  const [sourceId, setSourceId] = useState("");
  const [sort, setSort] = useState<CampaignLeadsSheetSort>("added_at");
  const [direction, setDirection] = useState<"asc" | "desc">("asc");
  const [offset, setOffset] = useState(0);
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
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
  }, [q, status, sourceId, sort, direction, clear]);

  const params = {
    q,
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
  const removedView = status === "REMOVED";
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
              label: "Removed",
              get: (r: CampaignLeadsSheetRow) => formatDate(r.removed_at),
            },
          ]
        : []),
    ],
    [sheet?.columns, removedView, memberName],
  );
  const visible = columns.filter((c) => !hidden.has(c.key));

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
        <div className="flex flex-wrap gap-2">
          {COUNT_TILES.map((tile) => (
            <button
              key={tile.key}
              type="button"
              aria-pressed={
                tile.status ? status === tile.status : status === ""
              }
              onClick={() => setStatus(tile.status ?? "")}
              className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-left text-xs shadow-card aria-pressed:border-brand-300 aria-pressed:bg-brand-50"
            >
              <span className="block text-slate-500">{tile.label}</span>
              <span className="block text-sm font-semibold text-slate-900">
                {sheet?.counts[tile.key] ?? "–"}
              </span>
            </button>
          ))}
        </div>
      </div>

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
          {(Object.keys(STATUS) as CampaignLeadStatus[]).map((key) => (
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
                    checked={!hidden.has(column.key)}
                    onChange={() => {
                      const next = new Set(hidden);
                      if (next.has(column.key)) next.delete(column.key);
                      else next.add(column.key);
                      setHidden(next);
                    }}
                  />
                  {column.label}
                </label>
              ))}
            </div>
          ) : null}
        </div>
      </div>

      <SelectionBar count={selection.count} onClear={selection.clear}>
        {sheet?.can_remove ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => setConfirmRemove(true)}
          >
            Remove from campaign
          </Button>
        ) : null}
        {mayDelete ? (
          <Button
            type="button"
            size="sm"
            variant="danger"
            loading={deletePreviewMutation.isPending}
            onClick={() => deletePreviewMutation.mutate()}
          >
            Delete lead{selection.count === 1 ? "" : "s"}
          </Button>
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
                <th className="border-b border-slate-200 px-3 py-2 text-left">
                  <SortHeader
                    label="Status"
                    active={sort === "status"}
                    direction={direction}
                    onClick={() => toggleSort("status")}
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
                  <td
                    colSpan={visible.length + 3}
                    className="px-3 py-8 text-center text-slate-500"
                  >
                    {sheetQuery.isLoading
                      ? "Loading leads…"
                      : "No leads match."}
                  </td>
                </tr>
              ) : (
                rows.map((row) => {
                  const rowEditable =
                    Boolean(sheet?.editable) &&
                    !row.erased &&
                    row.status !== "REMOVED";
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
                      <td className="whitespace-nowrap border-b border-slate-100 px-3 py-1.5">
                        <StatusBadge tone={STATUS[row.status].tone}>
                          {STATUS[row.status].label}
                        </StatusBadge>
                        {row.exclusion_reason ? (
                          <span className="ml-1.5 text-xs text-slate-500">
                            {row.exclusion_reason.replace(/_/g, " ")}
                          </span>
                        ) : null}
                      </td>
                      {visible.map((column) => (
                        <td
                          key={column.key}
                          className="max-w-[14rem] border-b border-slate-100 px-3 py-1.5 text-slate-700"
                        >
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
            Everything personal about these people is erased in every campaign,
            list and conversation. This can&apos;t be undone.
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
