export type RoleCode = "OWNER" | "ADMIN" | "MANAGER" | "MEMBER" | "VIEWER";

export type Profile = {
  id: string;
  display_name: string | null;
  email: string | null;
};

export type WorkspaceListItem = {
  workspace_id: string;
  workspace_name: string;
  workspace_status: string;
  membership_id: string;
  role_code: RoleCode;
  membership_version: number;
};

export type Workspace = {
  id: string;
  name: string;
  status: string;
  defaults: Record<string, unknown>;
  /** The timezone in use; daily sending limits reset at its midnight. */
  timezone: string;
  version: number;
  role_code: RoleCode;
};

export type WorkspaceCreateResult = {
  id: string;
  name: string;
  status: string;
  role_code: RoleCode;
  membership_id: string;
  membership_version: number;
};

export type Membership = {
  membership_id: string;
  user_id: string;
  display_name: string | null;
  role_code: RoleCode;
  status: "ACTIVE" | "REVOKED";
  version: number;
  joined_at: string;
  revoked_at: string | null;
};

export type LeadStatus = "ACTIVE" | "ARCHIVED";

export type LeadValidationStatus =
  | "UNKNOWN"
  | "VALID"
  | "INVALID"
  | "RISKY"
  | "CATCH_ALL"
  | "DISPOSABLE";

// Optional profile fields; names match backend app/modules/leads/fields.py.
export type LeadProfile = {
  phone: string | null;
  department: string | null;
  experience_years: number | null;
  linkedin_url: string | null;
  website: string | null;
  city: string | null;
  state: string | null;
  country: string | null;
  company_website: string | null;
  company_industry: string | null;
  company_founded_year: number | null;
  company_linkedin_url: string | null;
};

export type LeadProfileKey = keyof LeadProfile;

export type Lead = LeadProfile & {
  id: string;
  workspace_id: string;
  email: string;
  canonical_address: string;
  normalization_version: number;
  first_name: string | null;
  last_name: string | null;
  company: string | null;
  title: string | null;
  custom_fields: Record<string, unknown>;
  status: LeadStatus;
  validation_status: LeadValidationStatus;
  validated_at: string | null;
  contact_revision: number;
  archived_at: string | null;
  // Set once the person's data was erased; the row stays as an empty shell.
  erased_at?: string | null;
  version: number;
  created_at: string;
  updated_at: string;
};

export type LeadListSummary = {
  id: string;
  name: string;
  archived_at: string | null;
};

export type LeadDetail = Lead & {
  lists: LeadListSummary[];
};

export type LeadListItem = Lead & {
  list_count: number;
};

export type LeadPage = {
  items: LeadListItem[];
  next_cursor: string | null;
  // Every match; only counted when a page number is requested.
  total?: number | null;
};

export type LeadList = {
  id: string;
  workspace_id: string;
  name: string;
  archived_at: string | null;
  membership_revision: number;
  member_count: number;
  version: number;
  created_at: string;
  updated_at: string;
};

export type LeadListPage = {
  items: LeadList[];
  next_cursor: string | null;
};

export type LeadListMember = {
  lead: Lead;
  added_by: string | null;
  added_at: string;
};

export type LeadListMemberPage = {
  items: LeadListMember[];
  next_cursor: string | null;
};

// --- Imports ---

export type ImportKind = "LEADS" | "SUPPRESSION";
export type ImportStatus =
  | "PENDING"
  | "PROCESSING"
  | "COMPLETED"
  | "COMPLETED_WITH_ERRORS"
  | "FAILED";
// What a row does to a lead that already exists: fill its empty fields, also replace
// its values, or leave it alone.
export type ExistingLeads = "fill" | "overwrite" | "skip";
export type ImportRowStatus = "ACCEPTED" | "DUPLICATE" | "REJECTED";

export type ImportJob = {
  id: string;
  workspace_id: string;
  initiator_id: string;
  import_kind: ImportKind;
  mapping: {
    blank_lines_skipped?: number;
    source_filename?: string;
    existing_leads?: ExistingLeads;
    [key: string]: unknown;
  };
  list_id: string | null;
  status: ImportStatus;
  total_rows: number | null;
  processed_rows: number;
  accepted_rows: number;
  duplicate_rows: number;
  rejected_rows: number;
  failure_summary: string | null;
  version: number;
  created_at: string;
  updated_at: string;
};

export type ImportJobPage = {
  items: ImportJob[];
  next_cursor: string | null;
};

export type ImportRowResult = {
  row_number: number;
  status: ImportRowStatus;
  lead_id: string | null;
  suppression_id: string | null;
  validation_reason: string | null;
};

// Rows per outcome; `reason` is the code without per-row detail.
export type ImportOutcomeCount = {
  status: ImportRowStatus | "READY";
  reason: string | null;
  count: number;
};

export type ImportRowResultPage = {
  items: ImportRowResult[];
  next_cursor: string | null;
  summary: ImportOutcomeCount[];
};

export type ImportPreviewRow = {
  row_number: number;
  email: string;
  status: "READY" | "DUPLICATE" | "REJECTED";
  reason: string | null;
};

export type ImportPreviewOut = {
  total_rows: number;
  blank_lines_skipped: number;
  summary: ImportOutcomeCount[];
  rows: ImportPreviewRow[];
};

export type ImportUploadOut = {
  storage_object_key: string;
  storage_object_version: string;
  storage_object_digest: string;
  headers: string[];
  sample_rows: Record<string, string>[];
  detected_total_rows: number;
  warnings: string[];
  blank_lines_skipped: number;
};

export type ImportCreateIn = {
  storage_object_key: string;
  storage_object_version: string;
  storage_object_digest: string;
  import_kind: ImportKind;
  mapping: {
    columns: Record<string, string>;
    source_filename?: string | null;
  };
  list_id?: string | null;
  existing_leads?: ExistingLeads;
};

// --- Suppression ---

export type SuppressionReason =
  | "MANUAL"
  | "UNSUBSCRIBE"
  | "HARD_BOUNCE"
  | "COMPLAINT";
export type SuppressionStatus = "ACTIVE" | "RELEASED";

export type Suppression = {
  id: string;
  workspace_id: string;
  email: string;
  canonical_address: string;
  reason: SuppressionReason;
  status: SuppressionStatus;
  first_observed_at: string;
  last_observed_at: string;
  released_at: string | null;
  release_actor_id: string | null;
  removable: boolean;
  version: number;
  created_at: string;
  updated_at: string;
};

export type SuppressionPage = {
  items: Suppression[];
  next_cursor: string | null;
};

// --- Templates ---

export type TemplateMode = "STANDARD";

export type TemplateListItem = {
  id: string;
  workspace_id: string;
  name: string;
  current_version_id: string | null;
  mode: TemplateMode;
  archived_at: string | null;
  version: number;
  created_at: string;
  updated_at: string;
  current_revision: number | null;
  subject: string | null;
};

export type TemplateDetail = {
  id: string;
  workspace_id: string;
  name: string;
  current_version_id: string | null;
  mode: TemplateMode;
  archived_at: string | null;
  version: number;
  created_at: string;
  updated_at: string;
  current_revision: number | null;
  subject: string;
  body_html: string;
  preheader?: string | null;
  variable_schema: Record<string, unknown>;
  content_digest: string;
  renderer_version: number;
  version_created_at: string | null;
};

export type TemplatePage = {
  items: TemplateListItem[];
  next_cursor: string | null;
};

export type TemplateVersion = {
  id: string;
  template_id: string;
  revision: number;
  subject: string;
  body_html: string;
  preheader?: string | null;
  variable_schema: Record<string, unknown>;
  content_digest: string;
  renderer_version: number;
  created_at: string;
};

export type EmailEditorMode = "VISUAL" | "HTML";

export type TemplatePreviewResult = {
  subject: string;
  body_html: string;
  // Rendered pre-header text; "" (or absent from older servers) when none.
  preheader?: string;
  detected_variables: string[];
  missing_variables: string[];
  // The plain-text part sent with the HTML (ADR-0025).
  text_body?: string;
  // What the safety sanitizer removed (and saving will remove), e.g. "1 script".
  removed_content?: string[];
};

export type MailboxConnectionState =
  | "CONNECTED"
  | "DISCONNECTED"
  | "RECONNECT_REQUIRED";

export type MailboxHealthState = "HEALTHY" | "DEGRADED" | "UNKNOWN";

export type MailboxPolicyState = "ENABLED" | "DISABLED" | "RESTRICTED";

// The hold placed on a mailbox whose emails bounced too often. The numbers are the
// ones it was paused on; null if a hold's text does not carry them.
export type MailboxBounceHold = {
  held_at: string;
  bounce_rate: number | null;
  bounced: number | null;
  sent: number | null;
};

export type BounceReason = { label: string; count: number };

export type MailboxListItem = {
  id: string;
  provider: "GMAIL" | "MICROSOFT" | "SMTP";
  email_address: string;
  sender_display_name: string | null;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
  policy_state: MailboxPolicyState;
  policy_reason: string | null;
  circuit_state: string;
  sync_state: string;
  created_at: string;
  updated_at: string;
  /** RECONNECT_REQUIRED here: connected without permission to read email. */
  reply_sync_status?: ReplySyncStatus;
  // Absent on a server that predates it (I-102); null when not held.
  bounce_hold?: MailboxBounceHold | null;
};

export type SmtpSecurityMode = "STARTTLS" | "IMPLICIT_TLS";

export type SmtpConfigView = {
  host: string;
  port: number;
  security_mode: SmtpSecurityMode;
  username: string;
  // Reply detection reads the mailbox over IMAP; all null when not configured.
  imap_host?: string | null;
  imap_port?: number | null;
  imap_security_mode?: SmtpSecurityMode | null;
  imap_username?: string | null;
};

export type ReplySyncStatus =
  | "ENABLED"
  | "RECONNECT_REQUIRED"
  | "IMAP_NOT_CONFIGURED"
  | "UNSUPPORTED";

export type MailboxDetail = {
  id: string;
  provider: "GMAIL" | "MICROSOFT" | "SMTP";
  email_address: string;
  sender_display_name: string | null;
  signature_html: string | null;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
  policy_state: MailboxPolicyState;
  policy_reason: string | null;
  circuit_state: string;
  sync_state: string;
  blocked_until: string | null;
  pending_safety_count: number;
  current_connection_generation: number;
  config_version: number;
  version: number;
  created_at: string;
  updated_at: string;
  smtp_config?: SmtpConfigView | null;
  reply_sync_status?: ReplySyncStatus;
  // Absent on a server that predates it (I-102); null when not held.
  bounce_hold?: MailboxBounceHold | null;
};

export type GmailConnectStartResult = {
  authorization_url: string;
  expires_at: string;
};

export type GmailConnectCompleteResult = {
  mailbox_id: string;
  provider: string;
  email_address: string;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
};

export type MicrosoftConnectStartResult = {
  authorization_url: string;
  expires_at: string;
};

export type MicrosoftConnectCompleteResult = {
  mailbox_id: string;
  provider: string;
  email_address: string;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
};

export type SmtpConnectInput = {
  host: string;
  port: number;
  security_mode: SmtpSecurityMode;
  username: string;
  password: string;
  email_address: string;
  sender_display_name?: string | null;
  imap_host?: string;
  imap_port?: number;
  imap_security_mode?: SmtpSecurityMode;
  imap_username?: string;
  imap_password?: string;
};

export type SmtpConnectResult = {
  mailbox_id: string;
  provider: string;
  email_address: string;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
};

export type SmtpUpdateInput = {
  host?: string;
  port?: number;
  security_mode?: SmtpSecurityMode;
  username?: string;
  // Omit entirely to keep the existing password.
  password?: string;
  sender_display_name?: string | null;
  imap_host?: string;
  imap_port?: number;
  imap_security_mode?: SmtpSecurityMode;
  imap_username?: string;
  imap_password?: string;
};

// A reason a mailbox is not sending (backend/app/modules/safety/holds_service.py).
export type SafetyHold = {
  id: string;
  kind: "HIGH_BOUNCE_RATE" | "RESYNC" | "OTHER";
  status: "ACTIVE" | "RESOLVED";
  reason: string;
  created_at: string;
  resolved_at: string | null;
  // Bounce holds only; absent on a server that predates I-102.
  bounce_rate?: number | null;
  bounced?: number | null;
  sent?: number | null;
  top_reasons?: BounceReason[];
};

// How much one mailbox may send (backend/app/modules/rate_limit/policy_service.py).
export type MailboxLimits = {
  // null when the mailbox has no limit row: it cannot send until one is set.
  daily_cap: number | null;
  min_spacing_seconds: number | null;
  configured: boolean;
  default_daily_cap: number;
  default_min_spacing_seconds: number;
  max_daily_cap: number;
  max_spacing_seconds: number;
};

export type MailboxLimitsInput = {
  daily_cap: number;
  min_spacing_seconds: number;
};

export type MailboxTestSendResult = {
  message_id: string;
  status: "SENT" | "FAILED" | "UNKNOWN_OUTCOME";
  recipient_email: string;
  provider_message_id?: string | null;
  accepted_at?: string | null;
  error_message?: string | null;
};

export type DisconnectMailboxResult = {
  mailbox_id: string;
  connection_state: "DISCONNECTED";
};

// --- Campaigns ---

export type CampaignStatus =
  | "DRAFT"
  | "SCHEDULED"
  | "RUNNING"
  | "PAUSED"
  | "ERROR"
  | "COMPLETED"
  | "ARCHIVED";

// Chosen once when the campaign is created and never changes (ADR-0011).
export type CampaignType = "STANDARD" | "HYPER_PERSONALIZED";

// Sender mailboxes of this campaign that are on hold for bounces, and how many of
// its emails wait behind them.
export type CampaignBounceHold = {
  mailboxes: { id: string; email_address: string }[];
  waiting: number;
};

// Leads whose email bounced for good, as a share of leads contacted, in percent.
export type CampaignBounceStats = {
  contacted: number;
  bounced: number;
  bounce_rate: number;
  top_reasons: BounceReason[];
};

export type CampaignListItem = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  status: CampaignStatus;
  // Absent on responses from a server that predates hyper-personalized campaigns.
  campaign_type?: CampaignType;
  draft_sequence_id: string | null;
  draft_audience_id: string | null;
  current_settings_id: string | null;
  // Absent on responses from a server that predates purge/erase.
  is_activated?: boolean;
  erased_at?: string | null;
  // Set only while PAUSED (absent on a server that predates pause metadata).
  paused_at?: string | null;
  // Absent on a server that predates the list's owner and start time.
  start_at?: string | null;
  creator_name?: string | null;
  // The card numbers (I-94); absent on a server that predates them.
  stats?: CampaignListStats | null;
  bounce_stats?: CampaignBounceStats | null;
  bounce_hold?: CampaignBounceHold | null;
  version: number;
  created_at: string;
  updated_at: string;
};

// in_campaign: leads still in the campaign (waiting or emailed), as the Audience
// card counts them. Both rates are a share of leads_emailed.
export type CampaignListStats = {
  in_campaign: number;
  sent: number;
  bounced: number;
  leads_emailed: number;
  replied: number;
  opened: number;
  reply_rate: number;
  open_rate: number;
  open_tracking_supported: boolean;
};

export type CampaignSort = "updated_desc" | "created_desc" | "name_asc";

export type CampaignCounts = {
  by_status: Partial<Record<CampaignStatus, number>>;
  not_archived: number;
  total: number;
};

export type CampaignPage = {
  items: CampaignListItem[];
  next_cursor: string | null;
};

export type CampaignDetail = {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  creator_id: string;
  status: CampaignStatus;
  campaign_type?: CampaignType;
  start_at: string | null;
  draft_sequence_id: string | null;
  draft_audience_id: string | null;
  current_settings_id: string | null;
  planning_status: "PENDING" | "READY";
  archived_at: string | null;
  error_reason: string | null;
  is_activated?: boolean;
  erased_at?: string | null;
  // Pause bookkeeping (ADR-0020). paused_at is set only while PAUSED.
  paused_at?: string | null;
  paused_total_seconds?: number;
  last_resumed_at?: string | null;
  // Only on the response to a pause: emails already being sent, which a pause
  // cannot recall.
  outstanding_attempts?: number | null;
  // Only when the campaign is read, not on the response to a change.
  bounce_stats?: CampaignBounceStats | null;
  bounce_hold?: CampaignBounceHold | null;
  // When it sends next and why not sooner; null unless scheduled or running.
  next_send?: CampaignNextSend | null;
  // CC/BCC on every email (ADR-0027); absent from older servers = none.
  email_cc?: string[];
  email_bcc?: string[];
  // Whether a reply from a CC'd/BCC'd person stops the lead's sequence.
  stop_on_participant_reply?: boolean;
  // Only on the response to a save: e.g. a CC address that is also a lead.
  cc_warnings?: string[];
  version: number;
  created_at: string;
  updated_at: string;
};

// --- Bulk actions and permanent removal ---

export type BulkItem = { id: string; expected_version: number };

export type BulkItemResult = {
  id: string;
  ok: boolean;
  code: string | null;
  message: string | null;
};

export type BulkActionResult = {
  results: BulkItemResult[];
  succeeded: number;
  failed: number;
};

export type ErasureResult = {
  operation: string;
  target_id: string;
  details: Record<string, unknown>;
  files_pending_cleanup: number;
};

export type SequenceStepKind = "EMAIL" | "WAIT";

export type StepAttachment = {
  id: string;
  step_id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  disposition: "ATTACHMENT" | "INLINE";
  // Token used in the body as <img src="cid:CONTENT_ID">.
  content_id: string;
  created_at: string;
};

export type SequenceStep = {
  id: string;
  sequence_id: string;
  campaign_id: string;
  position: number;
  kind: SequenceStepKind;
  email_subject: string | null;
  email_body_html: string | null;
  email_preheader?: string | null;
  // Follow-up sent as a reply to the previous email, with its subject (ADR-0021).
  email_same_thread?: boolean;
  // How the step is edited (ADR-0025); absent from older servers = VISUAL.
  email_editor_mode?: EmailEditorMode;
  // ADR-0027: the campaign's CC/BCC, this step's own (REPLACE) or none.
  email_cc_mode?: CcMode;
  email_cc?: string[];
  email_bcc?: string[];
  // Only on the response to a save.
  cc_warnings?: string[];
  attachments?: StepAttachment[];
  email_variable_schema: Record<string, unknown> | null;
  wait_duration_minutes: number | null;
  source_template_version_id: string | null;
  // Activated campaigns only (ADR-0020): leads that already received this email,
  // and unsent messages an edit would still change.
  sent_count?: number;
  unsent_count?: number;
  // Personalized campaigns: emails already written (frozen) / still to be written.
  written_count?: number;
  unwritten_count?: number;
  version: number;
  created_at: string;
  updated_at: string;
};

export type CcMode = "INHERIT" | "REPLACE" | "NONE";

// The CC/BCC one step would be sent with for one lead (ADR-0027 D12).
export type CopiesPreview = {
  cc: string[];
  bcc: string[];
  dropped: { field: "cc" | "bcc"; entry: string; reason: string }[];
  recipient_count: number;
};

export type SequencePreviewRecipient = {
  audience_member_id: string;
  lead_id: string;
  email: string | null;
  first_name: string | null;
  last_name: string | null;
  company: string | null;
  // The captured snapshot the real message renders with.
  variables: Record<string, unknown>;
};

export type SequencePreviewRecipients = {
  source: "AUDIENCE" | "NONE";
  items: SequencePreviewRecipient[];
  total: number | null;
  next_cursor: number | null;
};

export type CampaignSequence = {
  id: string | null;
  campaign_id: string;
  revision: number;
  status: "DRAFT" | "FROZEN" | "EMPTY";
  steps: SequenceStep[];
  // True when this user may edit the (frozen) sequence right now: the campaign is
  // paused, standard, and they may execute campaigns (ADR-0020).
  paused_edit_allowed?: boolean;
  // Steps at or before this position were reached by a lead: their content and
  // waits may change, their place in the sequence may not.
  structure_locked_through?: number;
  // To + the most CC/BCC any email has: each email counts as this many
  // recipients toward a mailbox's limit (ADR-0027 D7).
  max_recipients_per_email?: number;
};

export type CampaignMailbox = {
  mailbox_id: string;
  provider: "GMAIL" | "MICROSOFT" | "SMTP";
  email_address: string;
  sender_display_name: string | null;
  connection_state: MailboxConnectionState;
  health_state: MailboxHealthState;
  policy_state: MailboxPolicyState;
  policy_reason: string | null;
  active: boolean;
  allocation_position: number;
};

export type CampaignSettings = {
  id: string;
  campaign_id: string;
  revision: number;
  timezone: string;
  weekdays: number[];
  window_start_local: string;
  window_end_local: string;
  daily_limit: number | null;
  created_at: string;
};

export type AudienceStatus = "CAPTURING" | "READY" | "FAILED" | "ABANDONED";

export type CampaignAudience = {
  id: string;
  campaign_id: string;
  revision: number;
  status: AudienceStatus;
  started_at: string;
  completed_at: string | null;
  is_committed: boolean;
  total_candidates: number | null;
  processed_count: number;
  accepted_count: number | null;
  excluded_count: number | null;
  error_reason: string | null;
  selected_list_ids: string[];
  selected_lead_ids: string[];
};

// archived_lead/suppressed are exact; invalid_address_estimate is a residual
// (see backend AudienceExclusionBreakdown) since a lead with no resolvable
// email address never gets a campaign_audience_members row to count exactly.
// Leads being added to a paused campaign (ADR-0020).
export type CampaignSupplement = {
  id: string;
  campaign_id: string;
  revision: number;
  status: AudienceStatus;
  started_at: string;
  completed_at: string | null;
  total_candidates: number | null;
  processed_count: number;
  accepted_count: number | null;
  excluded_count: number | null;
  // reason -> count: already_enrolled, suppressed, archived_lead, ...
  exclusions: Record<string, number>;
  enroll_state: "NOT_STARTED" | "PENDING" | "PROCESSING" | "READY" | "FAILED";
  render_state: "NOT_STARTED" | "PENDING" | "PROCESSING" | "READY" | "FAILED";
  enrolled_count: number;
  // Passed the checks, then not added: deleted, archived or unsubscribed since.
  skipped_count: number;
  error_reason: string | null;
};

export type AudienceExclusionBreakdown = {
  archived_lead: number;
  suppressed: number;
  invalid_address_estimate: number;
};

export type PreflightIssue = {
  code: string;
  message: string;
  field_path: string | null;
  // The user must confirm this warning before launching or resuming.
  requires_confirmation?: boolean;
};

export type PreflightResult = {
  ready: boolean;
  errors: PreflightIssue[];
  warnings: PreflightIssue[];
};

export type CampaignReview = {
  campaign: CampaignDetail;
  sequence: CampaignSequence | null;
  mailboxes: CampaignMailbox[];
  settings: CampaignSettings | null;
  audience: CampaignAudience | null;
  preflight: PreflightResult;
};

export type PlanningJobStatus = {
  phase: "ENROLL" | "RENDER";
  state: "PENDING" | "PROCESSING" | "READY" | "FAILED";
  processed_count: number;
  total_count: number | null;
  // ENROLL only: handled but not enrolled (deleted, archived or unsubscribed since).
  skipped_count?: number | null;
  error_reason: string | null;
};

export type CampaignPlanning = {
  campaign_id: string;
  planning_status: "PENDING" | "READY";
  enroll: PlanningJobStatus | null;
  render: PlanningJobStatus | null;
  // Every FAILED enroll/render job of the current activation (supplements too)
  // and the first one's reason (ADR-0026). Absent from older servers.
  failed_jobs?: number;
  failure_reason?: string | null;
};

// --- Hyper-personalized campaigns ---

export type PersonalizationCapabilities = {
  enabled: boolean;
  model: string | null;
  // Whether the server can make interactive AI calls (company analysis and email
  // drafting). Older servers omit it, which the UI treats as "not available".
  ai_drafting_available?: boolean;
};

export type EmailFormat = "TEXT" | "HTML";
export type CompanySource = "WEBSITE" | "MANUAL";
export type BrandFontKey = "sans" | "humanist" | "serif" | "times" | "modern" | "mono";

// What the company does, from its website or from text the user typed (ADR-0016).
export type CompanyProfile = {
  source: CompanySource;
  url?: string | null;
  company_name: string;
  summary: string;
  services: string[];
  industries: string[];
  audience: string;
  tone_of_voice: string;
  key_messages: string[];
};

// Look-and-feel tokens for an HTML email (ADR-0017).
export type BrandKit = {
  logo_url: string | null;
  logo_alt: string;
  primary: string;
  accent: string;
  text: string;
  background: string;
  font_key: BrandFontKey;
  cta_url: string | null;
  cta_label: string;
};

export type PersonalizationConfig = {
  objective: string;
  offer: string;
  cta: string;
  target: string;
  problem_solved: string;
  tone: string;
  must_mention: string[];
  never_say: string[];
  // Optional: absent on campaigns saved before AI authoring existed.
  email_format?: EmailFormat | null;
  company?: CompanyProfile | null;
  brand?: BrandKit | null;
};

export type CompanyAnalysisSuggestions = {
  objective: string;
  offer: string;
  cta: string;
  tone: string;
};

export type CompanyAnalysis = {
  source: CompanySource;
  final_url: string | null;
  profile: CompanyProfile;
  // Only for a website: a typed description has nothing to extract a brand from.
  brand: BrandKit | null;
  suggestions: CompanyAnalysisSuggestions;
  pages_read: number;
  warnings: string[];
  brand_warnings: string[];
  model: string | null;
};

export type CompanyAnalysisInput =
  | { url: string }
  | { business: { company_name: string; description: string } };

export type LayoutPreview = { html: string; warnings: string[] };

export type ReferenceTemplatesResult = {
  sequence: CampaignSequence;
  model: string;
  theme: string;
  attempts: number;
  warnings: string[];
};

export type PersonalizationApproval = {
  status: "NONE" | "APPROVED" | "STALE";
  approved_at: string | null;
  approved_by: string | null;
};

export type PersonalizationState = {
  campaign_id: string;
  campaign_type: CampaignType;
  enabled: boolean;
  model: string | null;
  config: PersonalizationConfig | null;
  config_version: number | null;
  config_digest: string;
  approval: PersonalizationApproval;
};

export type PreviewFact = { id: string; source: "LEAD" | "WEBSITE"; text: string };

export type PreviewItem = {
  id: string;
  recipient: {
    audience_member_id: string;
    first_name: string | null;
    last_name: string | null;
    company: string | null;
    title: string | null;
  };
  step_id: string;
  step_position: number;
  state: "PENDING" | "OK" | "FAILED";
  subject: string | null;
  body_html: string | null;
  facts: PreviewFact[];
  research_summary: { status?: string; source_url?: string | null; excerpt?: string } | null;
  fallback_used: boolean;
  failure_codes: string[];
};

export type PreviewBatch = {
  batch_id: string;
  config_digest: string;
  current_digest: string;
  stale: boolean;
  created_at: string;
  expires_at: string;
  complete: boolean;
  all_ok: boolean;
  items: PreviewItem[];
};

export type GenerationProgress = {
  campaign_id: string;
  pending: number;
  succeeded: number;
  failed: number;
  superseded: number;
  fallback: number;
  oldest_pending_at: string | null;
  failure_codes: Record<string, number>;
  budget: {
    generation_used: number;
    generation_cap: number;
    preview_used: number;
    preview_cap: number;
    fetch_used: number;
    fetch_cap: number;
  };
};

export type InboxTab = "REPLIES" | "AUTO" | "ALL";

export type InboxFilter = "ALL" | "UNREAD" | "READ" | "REPLIED" | "UNLINKED" | "ARCHIVED";

export type ConversationListItem = {
  id: string;
  mailbox_id: string;
  mailbox_address: string;
  mailbox_provider: string;
  campaign_id: string | null;
  campaign_name: string | null;
  subject: string;
  snippet: string;
  latest_activity_at: string;
  is_read: boolean;
  read_at: string | null;
  archived_at: string | null;
  participant_email: string;
  participant_name: string | null;
  reply_status: string;
  message_count: number;
  /** False when no reply here was matched to a lead ("Not linked to a lead"). */
  is_linked?: boolean;
  /** A reply quotes one of this mailbox's Send-test emails. */
  is_test_reply?: boolean;
};

export type ConversationPage = {
  items: ConversationListItem[];
  next_cursor: string | null;
  has_more: boolean;
  /** Real replies nobody has read, whatever the tab and filters. */
  unread_count: number;
  tab_counts: Record<InboxTab, { conversations: number; leads: number }>;
};

export type MessageThreadItem = {
  id: string;
  direction: "INBOUND" | "OUTBOUND";
  sender_email: string;
  sender_name: string | null;
  recipient_email: string;
  recipient_name: string | null;
  // CC'd addresses (ADR-0027); BCC is never shown.
  cc_emails?: string[];
  subject: string;
  content_text: string | null;
  content_html: string | null;
  timestamp: string;
  status: string | null;
  sequence_step_id: string | null;
  /** 1-based step of the email (for a reply: the email that was replied to). */
  sequence_step_position?: number | null;
  association_status: string | null;
  classification: string | null;
};

export type ConversationDetail = {
  id: string;
  workspace_id: string;
  mailbox_id: string;
  mailbox_address: string;
  mailbox_provider: string;
  campaign_id: string | null;
  campaign_name: string | null;
  subject: string;
  latest_activity_at: string;
  created_at: string;
  is_read: boolean;
  read_at: string | null;
  archived_at: string | null;
  reply_status: string;
  participant_email: string;
  participant_name: string | null;
  lead_id: string | null;
  lead_company: string | null;
  is_linked?: boolean;
  is_test_reply?: boolean;
  messages: MessageThreadItem[];
};

export type ConversationActionResult = {
  id: string;
  is_read: boolean;
  read_at: string | null;
  archived_at: string | null;
  updated_at: string | null;
};

export type MailboxSyncStatusItem = {
  mailbox_id: string;
  email_address: string;
  provider: string;
  connection_status: string;
  sync_scope: string;
  sync_status: string;
  last_complete_at: string | null;
  failure_count: number;
};

export type InboxSyncStatusResponse = {
  mailboxes: MailboxSyncStatusItem[];
};

export type WorkspaceMember = {
  membership_id: string;
  user_id: string;
  display_name: string | null;
  email: string | null;
  role_code: RoleCode;
  status: "ACTIVE" | "REVOKED";
  version: number;
  joined_at: string;
  revoked_at: string | null;
};

/** Mirrors backend InvitationOut. invite_url and email_delivery are set only in
 * the create/resend response; invite_url only when the email was not sent
 * (ADR-0022). List responses carry neither. */
export type WorkspaceInvitation = {
  id: string;
  workspace_id: string;
  inviter_id: string;
  invited_email: string;
  role_code: RoleCode;
  status: "PENDING" | "ACCEPTED" | "REVOKED" | "EXPIRED";
  expires_at: string;
  created_at: string;
  invite_url?: string | null;
  email_delivery?: "sent" | "failed" | "not_configured" | null;
};

/** Mirrors backend InvitationVerifyOut (GET /invitations/verify). */
export type VerifiedInvitation = {
  invited_email: string;
  workspace_name: string;
  role_code: RoleCode;
  expires_at: string;
};

// Mirrors backend/app/modules/notifications/schemas.py.
export type CampaignNextSend = {
  reason:
    | "CAMPAIGN_START"
    | "PLANNED"
    | "OUTSIDE_WINDOW"
    | "DAILY_LIMIT"
    | "MAILBOX_COOLDOWN"
    | "DUE_NOW"
    | "PREPARING"
    | "MAILBOX_UNAVAILABLE"
    | "NOTHING_WAITING";
  at: string | null;
  // The current plan (I-120); absent from older servers.
  per_day?: number | null;
  finishes_at?: string | null;
};

export type NotificationItem = {
  id: string;
  workspace_id: string;
  recipient_user_id: string;
  type: string;
  summary: string | null;
  resource_link: string | null;
  read_at: string | null;
  created_at: string;
};

export type NotificationList = {
  items: NotificationItem[];
  total: number;
  unread_count: number;
};

export type NotificationPreferences = {
  email_enabled: boolean;
  in_app_enabled: boolean;
  categories: Record<string, boolean>;
};

export type DimensionUsage = {
  used: number;
  limit: number | null;
  unit: string;
};

export type WorkspaceUsage = {
  workspace_id: string;
  plan_name: string;
  dimensions: Record<string, DimensionUsage>;
  as_of: string;
};

// POST /leads/bulk-delete (I-86, ADR-0026): either ids or the Leads page filter.
export type LeadDeleteFilter = {
  q?: string | null;
  status?: "ACTIVE" | "ARCHIVED" | "ALL";
  list_id?: string | null;
};

export type LeadBulkDeleteResult = {
  dry_run: boolean;
  matched: number;
  in_active_campaigns: number;
  deleted: number;
  skipped: number;
  skipped_reasons: Record<string, number>;
};

// Campaign leads sheet (I-87, ADR-0026 §6).
export type CampaignLeadStatus =
  | "WILL_SEND"
  | "SENT"
  | "REPLIED"
  | "BOUNCED"
  | "UNSUBSCRIBED"
  | "EXCLUDED"
  | "REMOVED"
  | "DELETED";

// current: still in the campaign; removed: removed or deleted since; excluded: not
// added at capture (I-93).
export type CampaignLeadsSheetView = "current" | "removed" | "excluded" | "all";

export type CampaignLeadsSheetSort =
  | "added_at"
  | "email"
  | "first_name"
  | "last_name"
  | "company"
  | "status"
  | "last_activity";

export type CampaignLeadsSheetRow = {
  lead_id: string;
  lead_version: number;
  email: string;
  first_name: string | null;
  last_name: string | null;
  company: string | null;
  phone: string | null;
  // Extra fields the sequence uses: a lead field name or "custom.<name>".
  values: Record<string, unknown>;
  custom_fields: Record<string, unknown>;
  status: CampaignLeadStatus;
  exclusion_reason: string | null;
  source: string | null;
  added_at: string;
  last_activity_at: string | null;
  removed_at: string | null;
  removed_by: string | null;
  // REMOVED/DELETED only: removed from this campaign, archived after capture, or erased.
  removal_reason?: "removed" | "archived" | "deleted" | null;
  // The sequence stopped because a bounce on a CC'd email named no recipient
  // (ADR-0027 D9); shown for review, the lead is not counted as bounced.
  bounce_recipient_unclear?: boolean;
  erased: boolean;
};

export type CampaignLeadsSheet = {
  campaign_status: CampaignStatus;
  editable: boolean;
  read_only_reason: string | null;
  can_remove: boolean;
  can_refresh?: boolean;
  // Variables that are blank for leads still to be emailed.
  empty_variables?: PreflightIssue[];
  columns: { key: string; label: string }[];
  sources: { id: string; name: string }[];
  counts: {
    total: number;
    will_send: number;
    sent: number;
    replied: number;
    bounced: number;
    unsubscribed: number;
    excluded: number;
    removed: number;
    deleted: number;
  };
  total: number;
  limit: number;
  offset: number;
  rows: CampaignLeadsSheetRow[];
};
