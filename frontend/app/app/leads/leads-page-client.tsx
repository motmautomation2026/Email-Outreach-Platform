"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Archive,
  ListPlus,
  Loader2,
  Plus,
  RotateCcw,
  Search,
  ShieldOff,
  Trash2,
  UploadCloud,
  Users,
} from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { EmptyState } from "@/components/ui/empty-state";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { NumberedPagination } from "@/components/ui/pagination";
import { PageHeader } from "@/components/ui/page-header";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DropdownMenu } from "@/components/ui/dropdown-menu";
import { SelectionBar } from "@/components/ui/selection-bar";
import { TypeToConfirmDialog } from "@/components/ui/type-to-confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { AddLeadDialog } from "@/components/leads/add-lead-dialog";
import { CreateListDialog } from "@/components/leads/create-list-dialog";
import { CreateListFromFilterDialog } from "@/components/leads/create-list-from-filter-dialog";
import { ImportLeadsDialog } from "@/components/leads/import-leads-dialog";
import { formatLocation } from "@/lib/lead-fields";
import { leadDeletePhrase, summarizeBulk, summarizeLeadDelete } from "@/lib/bulk-summary";
import { ApiError } from "@/lib/api-client";
import { bulkDeleteLeads } from "@/lib/erasure-api";
import { errorMessage } from "@/lib/errors";
import {
  LEAD_SORTS,
  bulkArchiveLeads,
  bulkUnarchiveLeads,
  listLeadLists,
  listLeads,
  type LeadSort,
} from "@/lib/leads-api";
import { canEraseData, canManageContacts } from "@/lib/permissions";
import { useDebouncedValue } from "@/lib/use-debounced-value";
import { useSelection } from "@/lib/use-selection";
import { useWorkspace } from "@/lib/workspace-context";
import type { LeadBulkDeleteResult, LeadListItem } from "@/types/domain";

const PAGE_SIZES = [25, 50, 100] as const; // the server's maximum is 100
// Newest first; left out of the URL like the other defaults.
const DEFAULT_SORT: LeadSort = "created_desc";

type SortField = "name" | "email" | "company" | "created";

function SortHeader({
  field,
  sort,
  onSort,
  children,
}: {
  field: SortField;
  sort: LeadSort;
  onSort: (field: SortField) => void;
  children: React.ReactNode;
}) {
  const direction = sort.startsWith(`${field}_`) ? sort.slice(field.length + 1) : null;
  return (
    <th
      className="px-4 py-3"
      aria-sort={direction === "asc" ? "ascending" : direction === "desc" ? "descending" : "none"}
    >
      <button
        type="button"
        onClick={() => onSort(field)}
        className="inline-flex items-center gap-1 uppercase tracking-[0.06em] hover:text-slate-900"
      >
        {children}
        <span aria-hidden="true" className="w-2 text-[9px]">
          {direction === "asc" ? "▲" : direction === "desc" ? "▼" : ""}
        </span>
      </button>
    </th>
  );
}

function fullName(firstName: string | null, lastName: string | null) {
  return [firstName, lastName].filter(Boolean).join(" ") || "Unnamed lead";
}

function formatDate(value: string) {
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium" }).format(
    new Date(value),
  );
}

export function LeadsPageClient() {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const queryClient = useQueryClient();
  const { activeWorkspaceId, activeWorkspace } = useWorkspace();
  const [searchText, setSearchText] = useState(params.get("q") ?? "");
  const [addLeadOpen, setAddLeadOpen] = useState(false);
  const [editLead, setEditLead] = useState<LeadListItem | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [createListOpen, setCreateListOpen] = useState(false);
  const [createFromSelectionOpen, setCreateFromSelectionOpen] = useState(false);

  const debouncedSearch = useDebouncedValue(searchText, 350);
  const page = Math.max(1, Math.floor(Number(params.get("page"))) || 1);
  const pageSize = PAGE_SIZES.find((n) => String(n) === params.get("size")) ?? PAGE_SIZES[0];
  const status = (params.get("status") as "ACTIVE" | "ARCHIVED" | "ALL" | null) ?? "ACTIVE";
  const listId = params.get("list_id");
  const sort = LEAD_SORTS.find((value) => value === params.get("sort")) ?? DEFAULT_SORT;
  const mayManage = canManageContacts(activeWorkspace?.role_code);
  const mayErase = canEraseData(activeWorkspace?.role_code);
  const { toast } = useToast();
  const selection = useSelection();
  const [confirmBulkArchive, setConfirmBulkArchive] = useState(false);
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false);
  const [bulkDeleteError, setBulkDeleteError] = useState<string | null>(null);
  // "Select all N matching": the server resolves the filter, not this page (I-86).
  const [matchAll, setMatchAll] = useState(false);
  const [deletePreview, setDeletePreview] = useState<LeadBulkDeleteResult | null>(null);

  useEffect(() => {
    const next = new URLSearchParams(params.toString());
    if (debouncedSearch) next.set("q", debouncedSearch);
    else next.delete("q");
    next.delete("page");
    const href = `${pathname}?${next.toString()}`;
    if ((params.get("q") ?? "") !== debouncedSearch) {
      router.replace(href.endsWith("?") ? pathname : href);
    }
  }, [debouncedSearch, params, pathname, router]);

  const leadsQuery = useQuery({
    queryKey: [
      "workspace",
      activeWorkspaceId,
      "leads",
      { page, pageSize, q: params.get("q"), status, listId, sort },
    ],
    queryFn: () =>
      listLeads(activeWorkspaceId!, {
        limit: pageSize,
        page,
        q: params.get("q"),
        status,
        list_id: listId,
        sort,
      }),
    enabled: Boolean(activeWorkspaceId),
  });

  const listsQuery = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "lead-lists", "picker"],
    queryFn: () => listLeadLists(activeWorkspaceId!, { limit: 100 }),
    enabled: Boolean(activeWorkspaceId),
  });

  const leads = leadsQuery.data?.items ?? [];
  const total = leadsQuery.data?.total ?? leads.length;
  // Past the end (the last page's leads were deleted, or an old link).
  const lastPage = Math.max(1, Math.ceil(total / pageSize));
  const pastEnd = leadsQuery.isSuccess && total > 0 && page > lastPage;
  const activeSelected = leads.filter(
    (lead) => selection.selected.has(lead.id) && !lead.archived_at,
  );
  const archivedSelected = leads.filter(
    (lead) => selection.selected.has(lead.id) && lead.archived_at,
  );

  // Already-erased leads have nothing left to delete.
  const deletableSelected = leads.filter(
    (lead) => selection.selected.has(lead.id) && !lead.erased_at,
  );
  const pageFullySelected = leads.length > 0 && selection.count === leads.length;
  const morePages = total > leads.length;
  const deleteFilter = { q: params.get("q"), status, list_id: listId };
  const deleteTarget = matchAll
    ? { filter: deleteFilter }
    : { ids: deletableSelected.map((lead) => lead.id) };

  // A different list (filter, search, page) must never leave hidden rows selected.
  const paramsKey = params.toString();
  const { clear: clearSelection } = selection;
  useEffect(() => {
    clearSelection();
    setMatchAll(false);
  }, [status, listId, paramsKey, clearSelection]);

  const clearAll = () => {
    selection.clear();
    setMatchAll(false);
  };

  const matchCountQuery = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "leads", "delete-count", deleteFilter],
    queryFn: () =>
      bulkDeleteLeads(activeWorkspaceId!, { filter: deleteFilter }, { dryRun: true }),
    enabled: Boolean(activeWorkspaceId && matchAll),
  });

  const bulkMutation = useMutation({
    mutationFn: ({ restore }: { restore: boolean }) => {
      const source = restore ? archivedSelected : activeSelected;
      const items = source.map((lead) => ({
        id: lead.id,
        expected_version: lead.version,
      }));
      return restore
        ? bulkUnarchiveLeads(activeWorkspaceId!, items)
        : bulkArchiveLeads(activeWorkspaceId!, items);
    },
    onSuccess: (result, { restore }) => {
      queryClient.invalidateQueries({ queryKey: ["workspace", activeWorkspaceId, "leads"] });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead-lists"],
      });
      toast(
        summarizeBulk(result, restore ? "Restored" : "Archived"),
        result.failed > 0 ? "error" : undefined,
      );
      selection.clear();
      setConfirmBulkArchive(false);
    },
    onError: (error) => {
      setConfirmBulkArchive(false);
      toast(errorMessage(error), "error");
    },
  });

  // Count first (and how many are in active campaigns), then confirm.
  const deletePreviewMutation = useMutation({
    mutationFn: () => bulkDeleteLeads(activeWorkspaceId!, deleteTarget, { dryRun: true }),
    onSuccess: (preview) => {
      setDeletePreview(preview);
      setBulkDeleteError(null);
      setBulkDeleteOpen(true);
    },
    onError: (error) => toast(errorMessage(error), "error"),
  });

  const bulkDeleteMutation = useMutation({
    mutationFn: () => {
      const count = deletePreview?.matched ?? 0;
      return bulkDeleteLeads(activeWorkspaceId!, deleteTarget, {
        confirm: leadDeletePhrase(count),
        expectedCount: count,
      });
    },
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ["workspace", activeWorkspaceId, "leads"] });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "lead-lists"],
      });
      setBulkDeleteOpen(false);
      clearAll();
      toast(summarizeLeadDelete(result), result.skipped > 0 ? "error" : undefined);
    },
    onError: (error) => {
      queryClient.invalidateQueries({ queryKey: ["workspace", activeWorkspaceId, "leads"] });
      const message = errorMessage(error);
      if (error instanceof ApiError && error.code === "count_changed") {
        // Count again: the dialog then shows the new number to confirm.
        deletePreviewMutation.mutate(undefined, {
          onSuccess: () => setBulkDeleteError(message),
        });
      } else {
        setBulkDeleteError(message);
      }
    },
  });

  function updateParam(key: string, value: string) {
    const next = new URLSearchParams(params.toString());
    if (value) next.set(key, value);
    else next.delete(key);
    if (key !== "page") next.delete("page");
    const query = next.toString();
    router.push(query ? `${pathname}?${query}` : pathname);
  }

  // The active column flips direction; another column starts ascending, except
  // the date, which starts newest first.
  function changeSort(field: SortField) {
    const next: LeadSort = sort.startsWith(`${field}_`)
      ? (`${field}_${sort.endsWith("_asc") ? "desc" : "asc"}` as LeadSort)
      : field === "created"
        ? "created_desc"
        : (`${field}_asc` as LeadSort);
    updateParam("sort", next === DEFAULT_SORT ? "" : next);
  }

  const goToPage = (n: number) => updateParam("page", n > 1 ? String(n) : "");

  useEffect(() => {
    if (!pastEnd) return;
    const next = new URLSearchParams(paramsKey);
    next.set("page", String(lastPage));
    router.replace(`${pathname}?${next.toString()}`);
  }, [pastEnd, lastPage, paramsKey, pathname, router]);

  return (
    <main className="space-y-6">
      <PageHeader
        eyebrow="Audience"
        title="Leads"
        description="Workspace contacts for outreach and reusable lists."
        actions={
          <>
            <Button asChild variant="ghost">
              <Link href="/app/leads/lists">Lists</Link>
            </Button>
            {mayManage && leads.length > 0 ? (
              <Button type="button" variant="outline" onClick={() => setCreateListOpen(true)}>
                <ListPlus className="h-4 w-4" aria-hidden="true" />
                Create list from filter
              </Button>
            ) : null}
            {mayManage ? (
              <>
                <Button type="button" variant="outline" onClick={() => setImportOpen(true)}>
                  <UploadCloud className="h-4 w-4" aria-hidden="true" />
                  Import
                </Button>
                <Button type="button" onClick={() => setAddLeadOpen(true)}>
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  Add Lead
                </Button>
              </>
            ) : null}
          </>
        }
      />

      <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-card">
        <div className="grid gap-3 md:grid-cols-[1fr_180px_220px]">
          <div className="relative">
            <Search
              className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400"
              aria-hidden="true"
            />
            <Input
              value={searchText}
              onChange={(event) => setSearchText(event.target.value)}
              placeholder="Search name, email, company, title, or location"
              className="pl-9"
            />
          </div>
          <Select
            aria-label="Lead status"
            value={status}
            onChange={(event) => updateParam("status", event.target.value)}
          >
            <option value="ACTIVE">Active</option>
            <option value="ARCHIVED">Archived</option>
            <option value="ALL">All</option>
          </Select>
          <Select
            aria-label="Lead list filter"
            value={listId ?? ""}
            onChange={(event) => updateParam("list_id", event.target.value)}
          >
            <option value="">All lists</option>
            {(listsQuery.data?.items ?? []).map((list) => (
              <option key={list.id} value={list.id}>
                {list.name}
              </option>
            ))}
          </Select>
        </div>
        <div className="mt-3">
          <Link
            href="/app/leads/suppression"
            className="inline-flex items-center gap-1.5 text-sm font-medium text-slate-500 hover:text-slate-900"
          >
            <ShieldOff className="h-3.5 w-3.5" aria-hidden="true" />
            View suppression list
          </Link>
        </div>
      </section>

      {mayManage ? (
        <SelectionBar
          count={matchAll ? (matchCountQuery.data?.matched ?? selection.count) : selection.count}
          onClear={clearAll}
        >
          {mayErase && pageFullySelected && morePages && !matchAll ? (
            <Button type="button" variant="ghost" size="sm" onClick={() => setMatchAll(true)}>
              Select all leads matching this filter
            </Button>
          ) : null}
          {matchAll ? (
            <span className="text-brand-900">
              {matchCountQuery.isLoading
                ? "Counting matching leads…"
                : `All ${matchCountQuery.data?.matched ?? ""} leads matching this filter are selected.`}
            </span>
          ) : null}
          {!matchAll && activeSelected.length > 0 ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setCreateFromSelectionOpen(true)}
            >
              <ListPlus className="h-4 w-4" aria-hidden="true" />
              Create list from selected
            </Button>
          ) : null}
          {!matchAll && activeSelected.length > 0 ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setConfirmBulkArchive(true)}
            >
              <Archive className="h-4 w-4" aria-hidden="true" />
              Archive selected
            </Button>
          ) : null}
          {!matchAll && archivedSelected.length > 0 ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={bulkMutation.isPending}
              onClick={() => bulkMutation.mutate({ restore: true })}
            >
              <RotateCcw className="h-4 w-4" aria-hidden="true" />
              Restore selected
            </Button>
          ) : null}
          {mayErase && (matchAll || deletableSelected.length > 0) ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="text-red-600 hover:text-red-700"
              loading={deletePreviewMutation.isPending}
              onClick={() => deletePreviewMutation.mutate()}
            >
              <Trash2 className="h-4 w-4" aria-hidden="true" />
              Delete selected
            </Button>
          ) : null}
        </SelectionBar>
      ) : null}

      <section className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-card">
        {leadsQuery.isLoading || pastEnd ? (
          <div className="flex h-40 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-slate-400" />
          </div>
        ) : leadsQuery.error ? (
          <div className="p-5">
            <Alert>{errorMessage(leadsQuery.error)}</Alert>
          </div>
        ) : leadsQuery.data?.items.length === 0 ? (
          <EmptyState
            className="rounded-none border-0"
            icon={<Users />}
            title="No leads yet"
            description="Add a lead to start building this workspace's contact database, or import a CSV to bring in many at once."
            action={
              mayManage ? (
                <>
                  <Button onClick={() => setAddLeadOpen(true)}>
                    <Plus className="h-4 w-4" aria-hidden="true" />
                    Add lead
                  </Button>
                  <Button variant="outline" onClick={() => setImportOpen(true)}>
                    Import from CSV
                  </Button>
                </>
              ) : null
            }
          />
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="min-w-full divide-y divide-slate-200 text-sm">
                <thead className="bg-slate-50/80 text-left text-[11px] font-semibold uppercase tracking-[0.06em] text-slate-500">
                  <tr>
                    {mayManage ? (
                      <th className="w-10 px-4 py-3">
                        <input
                          type="checkbox"
                          aria-label="Select all leads on this page"
                          checked={leads.length > 0 && selection.count === leads.length}
                          onChange={(event) =>
                            event.target.checked
                              ? selection.setAll(leads.map((lead) => lead.id))
                              : selection.clear()
                          }
                          className="h-4 w-4 rounded border-slate-300 text-brand-600"
                        />
                      </th>
                    ) : null}
                    <th className="w-12 px-2 py-3">
                      <span className="sr-only">Actions</span>
                    </th>
                    <SortHeader field="name" sort={sort} onSort={changeSort}>
                      Lead
                    </SortHeader>
                    <SortHeader field="email" sort={sort} onSort={changeSort}>
                      Email
                    </SortHeader>
                    <SortHeader field="company" sort={sort} onSort={changeSort}>
                      Company
                    </SortHeader>
                    <th className="px-4 py-3">Job title</th>
                    <th className="px-4 py-3">Location</th>
                    <th className="px-4 py-3">Lists</th>
                    <SortHeader field="created" sort={sort} onSort={changeSort}>
                      Created
                    </SortHeader>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {leadsQuery.data?.items.map((lead) => (
                    <tr key={lead.id} className="hover:bg-slate-50">
                      {mayManage ? (
                        <td className="w-10 px-4 py-3">
                          <input
                            type="checkbox"
                            aria-label={`Select ${lead.email}`}
                            checked={selection.selected.has(lead.id)}
                            onChange={() => selection.toggle(lead.id)}
                            className="h-4 w-4 rounded border-slate-300 text-brand-600"
                          />
                        </td>
                      ) : null}
                      <td className="w-12 px-2 py-3">
                        <DropdownMenu
                          align="start"
                          label={`Actions for ${lead.email}`}
                          items={[
                            { label: "View", href: `/app/leads/${lead.id}` },
                            // An erased lead is a permanent empty record (the API refuses edits).
                            ...(mayManage && !lead.erased_at
                              ? [{ label: "Edit", onSelect: () => setEditLead(lead) }]
                              : []),
                          ]}
                        />
                      </td>
                      <td className="px-4 py-3 font-medium text-slate-900">
                        {/* One non-wrapping line: the name truncates, the badge keeps its place. */}
                        <div data-testid="lead-name-cell" className="flex max-w-xs items-center gap-2">
                          <Link
                            href={`/app/leads/${lead.id}`}
                            className="flex min-w-0 items-center gap-3 hover:text-brand-700"
                          >
                            <span
                              aria-hidden="true"
                              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-brand-50 text-[11px] font-bold uppercase text-brand-700"
                            >
                              {lead.erased_at
                                ? "–"
                                : (lead.first_name?.[0] ?? lead.email[0] ?? "") +
                                  (lead.last_name?.[0] ?? "")}
                            </span>
                            {(() => {
                              const name = lead.erased_at
                                ? "Erased lead"
                                : fullName(lead.first_name, lead.last_name);
                              return (
                                <span className="truncate" title={name}>
                                  {name}
                                </span>
                              );
                            })()}
                          </Link>
                          {lead.archived_at ? (
                            <span className="inline-flex shrink-0 items-center whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 text-xs font-medium text-slate-600">
                              {lead.erased_at ? "Erased" : "Archived"}
                            </span>
                          ) : null}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-slate-700">{lead.email}</td>
                      <td className="px-4 py-3 text-slate-700">
                        {lead.company ?? "No company"}
                      </td>
                      <td className="px-4 py-3 text-slate-700">{lead.title ?? "—"}</td>
                      <td className="px-4 py-3 text-slate-700">
                        {formatLocation(lead) || "—"}
                      </td>
                      <td className="px-4 py-3 text-slate-700">{lead.list_count}</td>
                      <td className="px-4 py-3 text-slate-700">
                        {formatDate(lead.created_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <NumberedPagination
              page={page}
              pageSize={pageSize}
              pageSizes={PAGE_SIZES}
              total={total}
              onPage={goToPage}
              onPageSize={(size) => updateParam("size", size === PAGE_SIZES[0] ? "" : String(size))}
            />
          </>
        )}
      </section>
      <ConfirmDialog
        open={confirmBulkArchive}
        title={`Archive ${activeSelected.length} lead${activeSelected.length === 1 ? "" : "s"}?`}
        description="Archived leads are left out of new campaigns and lists. You can restore them later. Their history is kept."
        confirmLabel="Archive"
        tone="danger"
        loading={bulkMutation.isPending}
        onCancel={() => setConfirmBulkArchive(false)}
        onConfirm={() => bulkMutation.mutate({ restore: false })}
      />
      <TypeToConfirmDialog
        open={bulkDeleteOpen}
        title={`Delete ${deletePreview?.matched ?? 0} lead${deletePreview?.matched === 1 ? "" : "s"} permanently?`}
        description={
          <>
            {deletePreview && deletePreview.in_active_campaigns > 0 ? (
              <span className="mb-2 block font-semibold text-red-700">
                {deletePreview.in_active_campaigns} lead
                {deletePreview.in_active_campaigns === 1 ? " is" : "s are"} in active
                campaigns; their unsent emails will be cancelled.
              </span>
            ) : null}
            Everything personal about these people is erased in every campaign, list and
            conversation, and they are removed from all lists. An empty record remains so
            campaign statistics still add up, and anyone who unsubscribed stays blocked from
            future emails. This can&apos;t be undone.
          </>
        }
        phrase={leadDeletePhrase(deletePreview?.matched ?? 0)}
        confirmLabel="Delete permanently"
        loading={bulkDeleteMutation.isPending}
        error={bulkDeleteError}
        onCancel={() => setBulkDeleteOpen(false)}
        onConfirm={() => bulkDeleteMutation.mutate()}
      />
      <AddLeadDialog open={addLeadOpen} onOpenChange={setAddLeadOpen} />
      {editLead ? (
        <AddLeadDialog open lead={editLead} onOpenChange={() => setEditLead(null)} />
      ) : null}
      <ImportLeadsDialog
        open={importOpen}
        onOpenChange={setImportOpen}
        defaultImportKind="LEADS"
        onImported={(job) => router.push(`/app/leads/imports/${job.id}`)}
      />
      <CreateListDialog
        open={createFromSelectionOpen}
        onOpenChange={setCreateFromSelectionOpen}
        preselectedLeadIds={activeSelected.map((lead) => lead.id)}
        onCreated={selection.clear}
      />
      <CreateListFromFilterDialog
        open={createListOpen}
        onOpenChange={setCreateListOpen}
        filters={{ q: params.get("q"), status, listId }}
      />
    </main>
  );
}
