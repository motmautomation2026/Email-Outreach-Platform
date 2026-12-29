import type { CampaignStatus } from "@/types/domain";

/** Counts are leads, except `sent`; rates are percent of `contacted`. */
export type MetricTotals = {
  contacted: number;
  sent: number;
  replies: number;
  auto_replies: number;
  bounces: number;
  opens: number;
  unsubscribes: number;
  reply_rate: number;
  auto_reply_rate: number;
  bounce_rate: number;
  open_rate: number;
  unsubscribe_rate: number;
};

export type PeriodPreset = "today" | "7d" | "30d" | "custom" | "all";

/** Calendar days in `timezone`; both null for all time. */
export type AnalyticsPeriod = {
  start_date: string | null;
  end_date: string | null;
  timezone: string;
};

export type DailyCount = { date: string; sent: number; replies: number; bounces: number };

export type AttentionKind =
  | "WORKSPACE_ON_HOLD"
  | "MAILBOX_ON_HOLD"
  | "MAILBOX_RECONNECT"
  | "MAILBOX_NOT_SYNCED"
  | "CAMPAIGN_ERROR"
  | "CAMPAIGN_STUCK_PREPARING"
  | "CAMPAIGN_HIGH_BOUNCE"
  | "UNKNOWN_OUTCOME"
  | "UNREAD_REPLIES";

export type AttentionItem = {
  kind: AttentionKind;
  mailbox_id: string | null;
  campaign_id: string | null;
  name: string | null;
  count: number | null;
  bounce_rate: number | null;
  last_sync_at: string | null;
};

export type DashboardCampaign = {
  id: string;
  name: string;
  status: CampaignStatus;
  totals: MetricTotals;
  last_activity_at: string | null;
};

export type DashboardMailbox = {
  id: string;
  email_address: string;
  status: "CONNECTED" | "ON_HOLD" | "RECONNECT" | "DISCONNECTED";
  sent_today: number;
  daily_limit: number | null;
  totals: MetricTotals;
  last_sync_at: string | null;
};

export type LatestReply = {
  conversation_id: string;
  campaign_id: string;
  campaign_name: string;
  sender_name: string | null;
  sender_email: string;
  snippet: string;
  received_at: string;
};

export type Dashboard = {
  period: AnalyticsPeriod;
  totals: MetricTotals;
  previous: MetricTotals;
  daily: DailyCount[];
  attention: AttentionItem[];
  campaigns: DashboardCampaign[];
  mailboxes: DashboardMailbox[];
  latest_replies: LatestReply[];
  open_tracking_supported: boolean;
  /** False until the database lets the app read sync times (migration 0060). */
  sync_times_available: boolean;
};

export type CampaignAnalytics = {
  campaign_id: string;
  period: AnalyticsPeriod;
  totals: MetricTotals;
  /** Null for all time. */
  previous: MetricTotals | null;
  steps: { step_id: string; position: number; subject: string | null; totals: MetricTotals }[];
  mailboxes: { mailbox_id: string; email_address: string; totals: MetricTotals }[];
  open_tracking_supported: boolean;
};

export type CampaignActivityType =
  | "SENT"
  | "OPENED"
  | "BOUNCED"
  | "REPLIED"
  | "UNSUBSCRIBED"
  | "COMPLAINED"
  | "FAILED";

export type CampaignActivityStatus = "SUCCESS" | "INFO" | "WARNING" | "ERROR";

export type ActivityExportFormat = "per_step" | "per_lead";

export interface CampaignActivityItem {
  id: string;
  type: CampaignActivityType;
  status: CampaignActivityStatus;
  occurred_at: string;
  recipient_email: string | null;
  lead_id: string | null;
  message_id: string | null;
  subject: string | null;
  step_position: number | null;
  detail: string | null;
  open_count: number | null;
}

export interface CampaignActivityPage {
  campaign_id: string;
  items: CampaignActivityItem[];
  next_cursor: string | null;
  has_more: boolean;
  // Present on the first page only; ignores the type filter.
  counts_by_type: Record<CampaignActivityType, number> | null;
  // The campaign has emails, sent or not yet, whatever the filters.
  has_emails: boolean;
  // The date filters are whole days in this timezone.
  timezone: string;
  click_tracking_supported: boolean;
  delivery_confirmation_supported: boolean;
}
