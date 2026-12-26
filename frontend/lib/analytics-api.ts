import { apiRequest } from "@/lib/api-client";
import type {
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

export type CampaignActivityParams = {
  type?: CampaignActivityType | null;
  status?: CampaignActivityStatus | null;
  startDate?: string | null;
  endDate?: string | null;
  q?: string | null;
  limit?: number;
  cursor?: string | null;
};

export async function getCampaignActivity(
  workspaceId: string,
  campaignId: string,
  params: CampaignActivityParams = {},
): Promise<CampaignActivityPage> {
  const query = new URLSearchParams();
  if (params.type) query.set("type", params.type);
  if (params.status) query.set("status", params.status);
  if (params.startDate) query.set("start_date", params.startDate);
  if (params.endDate) query.set("end_date", params.endDate);
  if (params.q) query.set("q", params.q);
  if (params.limit) query.set("limit", String(params.limit));
  if (params.cursor) query.set("cursor", params.cursor);

  const qs = query.toString();
  const endpoint = `/api/v1/workspaces/${workspaceId}/analytics/campaigns/${campaignId}/activity${qs ? `?${qs}` : ""}`;
  const response = await apiRequest<CampaignActivityPage>(endpoint);
  return response.data;
}
