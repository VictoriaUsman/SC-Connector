-- =====================================================================
-- Kalilos Connector — operational schema (Firestore -> Supabase migration)
--
-- Applied via scripts/apply-supabase-schema.py. Idempotent: every
-- statement is safe to re-run (CREATE TABLE/INDEX IF NOT EXISTS,
-- DROP POLICY IF EXISTS + CREATE POLICY).
--
-- Note: CREATE TABLE IF NOT EXISTS does not detect drift — re-running this
-- against an existing table with a different shape silently does nothing.
-- Future column additions need explicit ALTER TABLE ... ADD COLUMN IF NOT
-- EXISTS statements, not edits to the CREATE TABLE block below.
--
-- Does NOT touch `orders`/`ad_campaign_metrics` — those are created by
-- scripts/seed-supabase.py (Phase 1, daily_recap's BigQuery substitute)
-- and are untouched by this migration.
--
-- See docs/superpowers/specs/2026-09-01-firestore-to-supabase-migration-design.md
-- section 1 for the design this implements.
-- =====================================================================

CREATE TABLE IF NOT EXISTS clients (
    id text PRIMARY KEY,
    name text NOT NULL,
    marketplaces text[] NOT NULL DEFAULT '{}',
    account_type text NOT NULL DEFAULT 'seller',
    is_active boolean NOT NULL DEFAULT true,
    sp_api_secret_name text,
    ads_api_secret_name text,
    ads_profile_id text,
    ads_profile_ids jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Column additions (CREATE TABLE IF NOT EXISTS above doesn't detect drift —
-- see note at the top of this file).
ALTER TABLE clients ADD COLUMN IF NOT EXISTS selling_partner_id text;

CREATE TABLE IF NOT EXISTS schedules (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text,
    client_ids text[] NOT NULL DEFAULT '{}',
    api_source text NOT NULL,
    report_types text[] NOT NULL DEFAULT '{}',
    marketplaces text[] NOT NULL DEFAULT '{}',
    frequency text NOT NULL,
    schedule_config jsonb NOT NULL DEFAULT '{}'::jsonb,
    timeframe jsonb,
    folder_name text,
    subfolder_strategy text NOT NULL DEFAULT 'date',
    reconciliation_days int[] NOT NULL DEFAULT '{}',
    report_params jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_active boolean NOT NULL DEFAULT true,
    last_run_at timestamptz,
    last_run_status text,
    last_run_job_count jsonb,
    last_drive_folder_id text,
    next_run_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules (is_active, next_run_at);
CREATE INDEX IF NOT EXISTS idx_schedules_client_ids ON schedules USING gin (client_ids);

-- client_id and schedule_id are deliberately not FKs (unlike bot_configs
-- and events below): on-demand jobs have no schedule, and this avoids
-- blocking delete_schedule/delete_client on historical job rows.
CREATE TABLE IF NOT EXISTS jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id text NOT NULL,
    schedule_id uuid,
    execution_date date,
    status text NOT NULL DEFAULT 'pending',
    api_source text,
    report_type text,
    marketplace text,
    amazon_report_id text,
    gdrive_file_id text,
    gdrive_folder_id text,
    gdrive_path text,
    error_details jsonb,
    retry_count int NOT NULL DEFAULT 0,
    poll_count int NOT NULL DEFAULT 0,
    frequency text,
    report_date text,
    report_end_date text,
    trigger text,
    ingest_status text,
    ingest_error text,
    started_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    -- mode: "report" (async create-report -> poll -> download, the default
    -- every existing job predates this column under) or "api_call" (synchronous
    -- fetch_api path — Replenishment/S&S, Finances API transactions). Written by
    -- shared.workflow_launcher and api/main.py's on-demand route ever since the
    -- api_call path was added; missing from the original migration, so every
    -- api_call-mode job insert failed outright (UndefinedColumn) until now.
    mode text,
    -- retry_of: the original job a manually-retried job is a retry of
    -- (api/main.py's /jobs/<id>/retry). Same story as mode — always written,
    -- never actually a column.
    retry_of uuid REFERENCES jobs(id) ON DELETE SET NULL,
    -- row_count: rows delivered by an api_call-mode job (fetch_api has no
    -- report-file byte count to report, unlike the report pipeline).
    row_count int
);

CREATE INDEX IF NOT EXISTS idx_jobs_client_started ON jobs (client_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status_started ON jobs (status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_schedule_started ON jobs (schedule_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_schedule_execution ON jobs (schedule_id, execution_date);
CREATE INDEX IF NOT EXISTS idx_jobs_started ON jobs (started_at DESC);

CREATE TABLE IF NOT EXISTS job_launch_dedupe (
    dedupe_key text PRIMARY KEY,
    metadata jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS drive_folder_locks (
    lock_key text PRIMARY KEY,
    folder_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    start_date date NOT NULL,
    end_date date NOT NULL,
    status text NOT NULL DEFAULT 'upcoming',
    prior_event_id uuid REFERENCES events(id) ON DELETE SET NULL,
    manual_ads jsonb,
    manually_activated boolean NOT NULL DEFAULT false,
    activated_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_events_status ON events (status);

-- event_id attributes a job to the live event that triggered it (event_report_scheduler's
-- hourly/half-hourly Orders and Ads pulls, plus the prior-year backfill). Added after the
-- jobs table above since it references events, which is defined here — this column was
-- missing from the original migration even though event_report_scheduler has always written
-- it, so every event-triggered job insert failed outright (UndefinedColumn) until this was added.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS event_id uuid REFERENCES events(id) ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS bot_configs (
    client_id text PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE,
    channels jsonb,
    slack_channel_id text,
    slack_channel_name text,
    base_currency text,
    client_timezone text,
    marketplaces text[] NOT NULL DEFAULT '{}',
    hourly_bot jsonb,
    daily_recap_enabled boolean NOT NULL DEFAULT false,
    sku_breakdown_enabled boolean NOT NULL DEFAULT false,
    test_channel_id text,
    use_test_channel boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS bot_activity (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    "timestamp" timestamptz NOT NULL DEFAULT now() -- reserved word: always quote, e.g. SELECT "timestamp" FROM bot_activity
);

CREATE TABLE IF NOT EXISTS slack_thread_anchors (
    id text PRIMARY KEY,
    event_id text NOT NULL,
    channel_id text NOT NULL,
    event_date date NOT NULL,
    parent_ts text NOT NULL,
    created_by_client_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS drive_file_index (
    file_key text PRIMARY KEY,
    file_id text NOT NULL,
    folder_id text NOT NULL,
    name text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS oauth_states (
    state text PRIMARY KEY,
    data jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app_config (
    key text PRIMARY KEY,
    value jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------
-- FBA inbound expiration snapshots (INBOUND_EXPIRATION operation).
--
-- Written by functions/shared/inbound_store.py: one plan's rows are replaced
-- in a single transaction, only after every Amazon page for that plan was
-- fetched, so a failed refresh keeps the last complete snapshot. Scoped by
-- (client_id, marketplace, inbound_plan_id). marketplace_timezone is copied
-- from config.MARKETPLACE_TIMEZONES at sync time so the alert view can use the
-- marketplace's own calendar date without a second copy of that mapping.
-- ---------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS inbound_plans (
    client_id text NOT NULL,
    marketplace text NOT NULL,
    inbound_plan_id text NOT NULL,
    plan_name text,
    plan_status text,
    plan_created_at timestamptz,
    plan_last_updated_at timestamptz,   -- Amazon's lastUpdatedAt
    marketplace_timezone text NOT NULL,
    fetched_at timestamptz NOT NULL,    -- when this pull started reading the plan
    synced_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, marketplace, inbound_plan_id)
);

CREATE TABLE IF NOT EXISTS inbound_plan_shipments (
    client_id text NOT NULL,
    marketplace text NOT NULL,
    inbound_plan_id text NOT NULL,
    shipment_id text NOT NULL,                -- API path id
    shipment_confirmation_id text,            -- the FBA... number in Shipping Queue
    shipment_name text,
    shipment_status text,
    destination_type text,
    destination_warehouse_id text,
    tracking_ids text,                        -- ';'-joined small-parcel tracking ids
    bill_of_lading_number text,
    freight_bill_number text,
    PRIMARY KEY (client_id, marketplace, inbound_plan_id, shipment_id),
    FOREIGN KEY (client_id, marketplace, inbound_plan_id)
        REFERENCES inbound_plans (client_id, marketplace, inbound_plan_id) ON DELETE CASCADE
);

-- shipment_id = '' marks plan-level items not yet assigned to a shipment.
-- line_no keeps identical SKU/lot/date lines distinct and replays deterministic.
CREATE TABLE IF NOT EXISTS inbound_plan_items (
    client_id text NOT NULL,
    marketplace text NOT NULL,
    inbound_plan_id text NOT NULL,
    shipment_id text NOT NULL DEFAULT '',
    line_no int NOT NULL,
    msku text,
    asin text,
    fnsku text,
    quantity int,
    lot_code text,
    expiration date,                          -- NULL: Amazon supplied no date
    PRIMARY KEY (client_id, marketplace, inbound_plan_id, shipment_id, line_no),
    FOREIGN KEY (client_id, marketplace, inbound_plan_id)
        REFERENCES inbound_plans (client_id, marketplace, inbound_plan_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_inbound_items_expiration ON inbound_plan_items (expiration);

-- Alert rows, evaluated on the marketplace's current calendar date:
--   expiration absent                    -> missing
--   before today                         -> expired
--   today .. today + 90 days (inclusive) -> expiring_soon
--   later                                -> not listed
-- "missing" means Amazon supplied no date; it does not mean the product needs
-- one. Voided/errored plans and cancelled shipments are excluded. Sample:
--   SELECT * FROM inbound_expiration_alerts
--   WHERE client_id = 'acme' AND marketplace = 'US' ORDER BY expiration NULLS FIRST;
CREATE OR REPLACE VIEW inbound_expiration_alerts
WITH (security_invoker = true) AS
SELECT
    i.client_id, i.marketplace, i.inbound_plan_id, p.plan_name, p.plan_status,
    p.plan_last_updated_at,
    NULLIF(i.shipment_id, '') AS shipment_id,
    s.shipment_confirmation_id, s.shipment_status, s.destination_warehouse_id,
    i.msku, i.asin, i.fnsku, i.lot_code, i.quantity, i.expiration,
    CASE
        WHEN i.expiration IS NULL THEN 'missing'
        WHEN i.expiration < d.today THEN 'expired'
        ELSE 'expiring_soon'
    END AS alert_state,
    i.expiration - d.today AS days_to_expiry,
    d.today AS evaluated_on
FROM inbound_plan_items i
JOIN inbound_plans p
  ON p.client_id = i.client_id AND p.marketplace = i.marketplace
 AND p.inbound_plan_id = i.inbound_plan_id
LEFT JOIN inbound_plan_shipments s
  ON s.client_id = i.client_id AND s.marketplace = i.marketplace
 AND s.inbound_plan_id = i.inbound_plan_id AND s.shipment_id = i.shipment_id
CROSS JOIN LATERAL (
    SELECT (now() AT TIME ZONE p.marketplace_timezone)::date AS today
) d
WHERE COALESCE(p.plan_status, '') NOT IN ('VOIDED', 'ERRORED')
  AND COALESCE(s.shipment_status, '') NOT IN ('CANCELLED', 'DELETED', 'ABANDONED')
  AND (i.expiration IS NULL OR i.expiration <= d.today + 90);

-- ---------------------------------------------------------------------
-- Row Level Security — only `jobs` is readable by the anon/PostgREST
-- role (the frontend's realtime dashboard). Every other table is
-- service-role-only: server-side code connects via psycopg2 as the
-- `postgres` role, which has BYPASSRLS, so these policies never apply
-- to the backend — only to the frontend's anon Supabase client.
-- ---------------------------------------------------------------------

ALTER TABLE clients ENABLE ROW LEVEL SECURITY;
ALTER TABLE schedules ENABLE ROW LEVEL SECURITY;
ALTER TABLE jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE job_launch_dedupe ENABLE ROW LEVEL SECURITY;
ALTER TABLE drive_folder_locks ENABLE ROW LEVEL SECURITY;
ALTER TABLE drive_file_index ENABLE ROW LEVEL SECURITY;
ALTER TABLE oauth_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE events ENABLE ROW LEVEL SECURITY;
ALTER TABLE bot_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE bot_activity ENABLE ROW LEVEL SECURITY;
ALTER TABLE slack_thread_anchors ENABLE ROW LEVEL SECURITY;
ALTER TABLE inbound_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE inbound_plan_shipments ENABLE ROW LEVEL SECURITY;
ALTER TABLE inbound_plan_items ENABLE ROW LEVEL SECURITY;

-- No anon/authenticated policies on the inbound tables: service-role only. The
-- view runs as its caller (security_invoker), so it inherits that; the REVOKE is
-- belt-and-braces against Supabase's default grants on new public objects.
REVOKE ALL ON inbound_expiration_alerts FROM anon, authenticated;

DROP POLICY IF EXISTS jobs_public_read ON jobs;
CREATE POLICY jobs_public_read ON jobs FOR SELECT TO anon USING (true);

-- Supabase Realtime only emits postgres_changes events for tables in this
-- publication — required for the frontend's live job-status subscription
-- (design spec §4). Guarded because plain ALTER PUBLICATION ... ADD TABLE
-- errors if jobs is already a member (not idempotent on its own).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_publication_tables
        WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'jobs'
    ) THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE jobs;
    END IF;
END $$;
