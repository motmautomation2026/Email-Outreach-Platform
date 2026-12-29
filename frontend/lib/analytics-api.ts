import { apiDownload, apiRequest } from "@/lib/api-client";
import type {
  ActivityExportFormat,
  CampaignActivityPage,
  CampaignActivityStatus,
  CampaignActivityType,
  CampaignAnalytics,
  Dashboard,
  PeriodPreset,
} from "@/types/analytics";

/** `start` and `end` (first and last day) are used by "custom" only. */
export type PeriodChoice = { preset: PeriodPreset; start?: string; end?: string };

function periodQuery({ preset, start, end }: PeriodChoice): string {
  const query = new URLSearchParams({ period: preset });
  if (preset === "custom" && start && end) {
    query.set("start_date", start);
    query.set("end_date", end);
  }
  return query.toString();
}

export async function getDashboard(workspaceId: string, period: PeriodChoice): Promise<Dashboard> {
  const response = await apiRequest<Dashboard>(
    `/api/v1/workspaces/${workspaceId}/analytics/dashboard?${periodQuery(period)}`,
  );
  return response.data;
}

export async function getCampaignAnalytics(
  workspaceId: string,
  campaignId: string,
  period: PeriodChoice,
): Promise<CampaignAnalytics> {
  const response = await apiRequest<CampaignAnalytics>(
    `/api/v1/workspaces/${workspaceId}/analytics/campaigns/${campaignId}?${periodQuery(period)}`,
  );
  return response.data;
}

export type CampaignActivityFilters = {
  type?: CampaignActivityType | null;
  status?: CampaignActivityStatus | null;
  startDate?: string | null;
  endDate?: string | null;
  q?: string | null;
};

export type CampaignActivityParams = CampaignActivityFilters & {
  limit?: number;
  cursor?: string | null;
};

function filterQuery(filters: CampaignActivityFilters): URLSearchParams {
  const query = new URLSearchParams();
  if (filters.type) query.set("type", filters.type);
  if (filters.status) query.set("status", filters.status);
  if (filters.startDate) query.set("start_date", filters.startDate);
  if (filters.endDate) query.set("end_date", filters.endDate);
  if (filters.q) query.set("q", filters.q);
  return query;
}

export async function getCampaignActivity(
  workspaceId: string,
  campaignId: string,
  params: CampaignActivityParams = {},
): Promise<CampaignActivityPage> {
  const query = filterQuery(params);
  if (params.limit) query.set("limit", String(params.limit));
  if (params.cursor) query.set("cursor", params.cursor);

  const qs = query.toString();
  const endpoint = `/api/v1/workspaces/${workspaceId}/analytics/campaigns/${campaignId}/activity${qs ? `?${qs}` : ""}`;
  const response = await apiRequest<CampaignActivityPage>(endpoint);
  return response.data;
}

export function exportCampaignActivity(
  workspaceId: string,
  campaignId: string,
  format: ActivityExportFormat,
  filters: CampaignActivityFilters,
): Promise<{ blob: Blob; filename: string | null }> {
  const query = filterQuery(filters);
  query.set("format", format);
  return apiDownload(
    `/api/v1/workspaces/${workspaceId}/analytics/campaigns/${campaignId}/activity/export?${query}`,
    { method: "POST" },
  );
}
