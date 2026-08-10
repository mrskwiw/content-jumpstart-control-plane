-- VENDORED COPY — DO NOT EDIT HERE.
--
-- Source of truth: scripts/schema.sql in the INSTANCE APP repo
--   github.com/mrskwiw/content-jumpstart-backend @ 6e367e4
--   sha256(first16): 555b66d2a07698da   vendored: 2026-08-10
--
-- Vendored because the control plane must apply this schema to each new tenant
-- database, but it builds from its own repo and cannot reach the instance repo
-- at build time. Re-sync with scripts/sync_instance_schema.sh whenever the
-- instance schema changes — stale copy => new tenants get an old schema.
--
-- ============================================================
-- Content Jumpstart — Full PostgreSQL Schema
-- Applied to each new customer's Supabase project by provision_customer.py
-- Last updated: 2026-07-19
-- ============================================================

-- Schema version tracking (replaces SQLite PRAGMA user_version)
CREATE TABLE IF NOT EXISTS schema_versions (
    version    INTEGER PRIMARY KEY,
    applied_at TIMESTAMP WITH TIME ZONE DEFAULT now()
);

-- ── Core: users and credit packages ──────────────────────────────────────────

CREATE TABLE IF NOT EXISTS users (
    id                      TEXT PRIMARY KEY,
    email                   VARCHAR(255) UNIQUE NOT NULL,
    hashed_password         TEXT NOT NULL,
    full_name               VARCHAR(255),
    is_active               BOOLEAN DEFAULT true NOT NULL,
    is_superuser            BOOLEAN DEFAULT false NOT NULL,
    created_at              TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at              TIMESTAMP WITH TIME ZONE,
    credit_balance          INTEGER DEFAULT 1000 NOT NULL,
    total_credits_purchased INTEGER DEFAULT 0 NOT NULL,
    total_credits_used      INTEGER DEFAULT 0 NOT NULL,
    is_enterprise           BOOLEAN DEFAULT false NOT NULL,
    custom_credit_rate      NUMERIC,
    enterprise_notes        TEXT,
    mfa_enabled             BOOLEAN DEFAULT false NOT NULL,
    mfa_secret              VARCHAR(255),
    mfa_backup_codes        TEXT,
    mfa_enforced            BOOLEAN DEFAULT false NOT NULL,
    password_changed_at     TIMESTAMP WITH TIME ZONE,
    deleted_at              TIMESTAMP WITH TIME ZONE,
    is_deleted              BOOLEAN DEFAULT false NOT NULL,
    must_change_password    BOOLEAN DEFAULT false NOT NULL,  -- S-01.4f: force reset on first login
    -- GAP-AUTH-02. DB default TRUE so the raw-SQL-seeded instance admin (control
    -- plane) is verified; ORM signups still get the model default False and must verify.
    email_verified          BOOLEAN DEFAULT true NOT NULL,
    email_verified_at       TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_users_email      ON users(email);
CREATE INDEX IF NOT EXISTS idx_users_is_deleted ON users(is_deleted);
CREATE INDEX IF NOT EXISTS idx_users_deleted_at ON users(deleted_at);

-- ── Teams (COLLAB-01) ─────────────────────────────────────────────────────────
-- Placed before clients/projects so their team_id FK can reference teams(id).
CREATE TABLE IF NOT EXISTS teams (
    id            TEXT PRIMARY KEY,
    name          VARCHAR(255) NOT NULL,
    owner_user_id TEXT NOT NULL REFERENCES users(id),
    created_at    TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_teams_owner ON teams(owner_user_id);

CREATE TABLE IF NOT EXISTS team_members (
    id         TEXT PRIMARY KEY,
    team_id    TEXT NOT NULL REFERENCES teams(id),
    user_id    TEXT NOT NULL UNIQUE REFERENCES users(id),  -- one team per user
    role       VARCHAR(16) NOT NULL DEFAULT 'viewer',       -- owner|admin|editor|viewer
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_team_members_team ON team_members(team_id);
CREATE INDEX IF NOT EXISTS idx_team_members_user ON team_members(user_id);

CREATE TABLE IF NOT EXISTS credit_packages (
    id           TEXT PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    credits      INTEGER NOT NULL,
    price_usd    NUMERIC NOT NULL,
    package_type VARCHAR(50) DEFAULT 'package',
    is_active    BOOLEAN DEFAULT true,
    description  TEXT,
    created_at   TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at   TIMESTAMP WITH TIME ZONE
);

-- ── Cost tracking (replaces cost_tracking.db) ────────────────────────────────

CREATE TABLE IF NOT EXISTS api_calls (
    call_id                TEXT PRIMARY KEY,
    project_id             TEXT,
    operation              TEXT NOT NULL,
    model                  TEXT,
    input_tokens           INTEGER DEFAULT 0,
    output_tokens          INTEGER DEFAULT 0,
    cache_creation_tokens  INTEGER DEFAULT 0,
    cache_read_tokens      INTEGER DEFAULT 0,
    cost                   NUMERIC(12, 6) DEFAULT 0,
    timestamp              TIMESTAMP WITH TIME ZONE DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_api_calls_project_id ON api_calls(project_id);
CREATE INDEX IF NOT EXISTS idx_api_calls_timestamp  ON api_calls(timestamp);
CREATE INDEX IF NOT EXISTS idx_api_calls_operation  ON api_calls(operation);

CREATE TABLE IF NOT EXISTS budget_alerts (
    alert_id         TEXT PRIMARY KEY,
    project_id       TEXT UNIQUE,
    budget_limit     NUMERIC(12, 6),
    alert_threshold  NUMERIC(5, 4),
    enabled          BOOLEAN DEFAULT true,
    created_at       TIMESTAMP WITH TIME ZONE DEFAULT now()
);

-- ── Clients ───────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS clients (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES users(id),  -- creator (created_by)
    team_id             TEXT REFERENCES teams(id),           -- COLLAB-01: owning team (access axis)
    name                VARCHAR(255) NOT NULL,
    email               VARCHAR(255),
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT now(),
    business_description TEXT,
    ideal_customer      TEXT,
    main_problem_solved TEXT,
    tone_preference     VARCHAR(255) DEFAULT 'professional',
    platforms           JSONB,
    customer_pain_points JSONB,
    customer_questions  JSONB,
    industry            VARCHAR(255),
    keywords            JSONB,
    competitors         JSONB,
    location            VARCHAR(255),
    founder_name        VARCHAR(255),
    brand_personality   JSONB,
    tone_to_avoid       TEXT,
    data_usage          VARCHAR(50) DEFAULT 'moderate',
    stories             JSONB,
    misconceptions      JSONB,
    measurable_results  TEXT,
    posting_frequency   VARCHAR(255),
    main_cta            VARCHAR(255),
    key_phrases         JSONB,
    recommended_platforms JSONB,
    deleted_at          TIMESTAMP WITH TIME ZONE,
    is_deleted          BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_clients_user_id    ON clients(user_id);
CREATE INDEX IF NOT EXISTS idx_clients_team_id    ON clients(team_id);
CREATE INDEX IF NOT EXISTS idx_clients_name       ON clients(name);
CREATE INDEX IF NOT EXISTS idx_clients_is_deleted ON clients(is_deleted);
CREATE INDEX IF NOT EXISTS idx_clients_deleted_at ON clients(deleted_at);

CREATE TABLE IF NOT EXISTS client_keywords (
    id                  BIGSERIAL PRIMARY KEY,
    client_id           TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    research_result_id  TEXT,
    keyword             VARCHAR(200) NOT NULL,
    keyword_type        VARCHAR(20) NOT NULL,
    search_intent       VARCHAR(20),
    difficulty          VARCHAR(10),
    monthly_volume      VARCHAR(30),
    relevance_score     NUMERIC,
    quality_score       NUMERIC,
    source              VARCHAR(20) DEFAULT 'manual' NOT NULL,
    is_active           BOOLEAN DEFAULT true NOT NULL,
    notes               VARCHAR(500),
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at          TIMESTAMP WITH TIME ZONE DEFAULT now(),
    CONSTRAINT uq_client_keyword_type UNIQUE (client_id, keyword, keyword_type)
);
CREATE INDEX IF NOT EXISTS idx_client_keywords_client_id ON client_keywords(client_id);
CREATE INDEX IF NOT EXISTS idx_client_keywords_lookup    ON client_keywords(client_id, keyword_type, is_active);
CREATE INDEX IF NOT EXISTS idx_client_keywords_result    ON client_keywords(research_result_id);

-- ── Project pipeline ──────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS projects (
    id                    TEXT PRIMARY KEY,
    user_id               TEXT NOT NULL REFERENCES users(id),  -- creator (created_by)
    team_id               TEXT REFERENCES teams(id),           -- COLLAB-01: owning team (access axis)
    client_id             TEXT NOT NULL REFERENCES clients(id),
    name                  VARCHAR(255) NOT NULL,
    status                VARCHAR(50) NOT NULL DEFAULT 'draft',
    templates             JSONB,
    template_quantities   JSONB,
    num_posts             INTEGER,
    price_per_post        NUMERIC DEFAULT 40.0,
    research_price_per_post NUMERIC DEFAULT 0.0,
    total_price           NUMERIC,
    posts_cost            NUMERIC,
    research_addon_cost   NUMERIC,
    tools_cost            NUMERIC,
    discount_amount       NUMERIC,
    selected_tools        JSONB,
    platforms             JSONB,
    target_platform       VARCHAR(50) DEFAULT 'blog',
    tone                  VARCHAR(255),
    created_at            TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at            TIMESTAMP WITH TIME ZONE,
    deleted_at            TIMESTAMP WITH TIME ZONE,
    is_deleted            BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_user_id    ON projects(user_id);
CREATE INDEX IF NOT EXISTS idx_projects_team_id    ON projects(team_id);
CREATE INDEX IF NOT EXISTS idx_projects_client_id  ON projects(client_id);
CREATE INDEX IF NOT EXISTS idx_projects_status     ON projects(status);
CREATE INDEX IF NOT EXISTS idx_projects_is_deleted ON projects(is_deleted);
CREATE INDEX IF NOT EXISTS idx_projects_deleted_at ON projects(deleted_at);
CREATE INDEX IF NOT EXISTS ix_projects_created_at_id ON projects(created_at, id);
CREATE INDEX IF NOT EXISTS ix_projects_user_status   ON projects(user_id, status);

CREATE TABLE IF NOT EXISTS briefs (
    id         TEXT PRIMARY KEY,
    project_id TEXT NOT NULL UNIQUE REFERENCES projects(id),
    content    TEXT NOT NULL,
    source     VARCHAR(50) NOT NULL,
    file_path  VARCHAR(500),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    id                          TEXT PRIMARY KEY,
    project_id                  TEXT NOT NULL REFERENCES projects(id),
    is_batch                    BOOLEAN DEFAULT false,
    started_at                  TIMESTAMP WITH TIME ZONE DEFAULT now(),
    completed_at                TIMESTAMP WITH TIME ZONE,
    status                      VARCHAR(50) NOT NULL DEFAULT 'pending',
    logs                        JSONB,
    error_message               TEXT,
    total_input_tokens          INTEGER,
    total_output_tokens         INTEGER,
    total_cache_creation_tokens INTEGER,
    total_cache_read_tokens     INTEGER,
    total_cost_usd              NUMERIC,
    estimated_cost_usd          NUMERIC,
    qa_score                    NUMERIC
);
CREATE INDEX IF NOT EXISTS idx_runs_project_id    ON runs(project_id);
CREATE INDEX IF NOT EXISTS ix_runs_project_status ON runs(project_id, status);
CREATE INDEX IF NOT EXISTS ix_runs_started_at     ON runs(started_at);

CREATE TABLE IF NOT EXISTS posts (
    id               TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL REFERENCES projects(id),
    run_id           TEXT NOT NULL REFERENCES runs(id),
    content          TEXT NOT NULL,
    template_id      VARCHAR(255),
    template_name    VARCHAR(255),
    variant          INTEGER,
    word_count       INTEGER,
    readability_score NUMERIC,
    has_cta          BOOLEAN,
    status           VARCHAR(50) NOT NULL DEFAULT 'approved',
    flags            JSONB,
    target_platform  VARCHAR(50),
    created_at       TIMESTAMP WITH TIME ZONE DEFAULT now(),
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    cache_read_tokens INTEGER,
    cost_usd         NUMERIC,
    twitter_share_copy VARCHAR(280),
    is_placeholder   BOOLEAN DEFAULT false,
    deleted_at       TIMESTAMP WITH TIME ZONE,
    is_deleted       BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_posts_project_id   ON posts(project_id);
CREATE INDEX IF NOT EXISTS idx_posts_run_id       ON posts(run_id);
CREATE INDEX IF NOT EXISTS ix_posts_project_status ON posts(project_id, status);
CREATE INDEX IF NOT EXISTS ix_posts_status_created ON posts(status, created_at);
CREATE INDEX IF NOT EXISTS ix_posts_platform_status ON posts(target_platform, status);

-- Post comments (COLLAB-01 / GAP-UI-03) — team review feedback on a post.
CREATE TABLE IF NOT EXISTS comments (
    id             TEXT PRIMARY KEY,
    post_id        TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    author_user_id TEXT NOT NULL REFERENCES users(id),
    body           TEXT NOT NULL,
    created_at     TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comments_post   ON comments(post_id);
CREATE INDEX IF NOT EXISTS idx_comments_author ON comments(author_user_id);

-- Post approval gate (COLLAB-01 / GAP-UI-03) — one review record per post.
CREATE TABLE IF NOT EXISTS post_approvals (
    id                   TEXT PRIMARY KEY,
    post_id              TEXT NOT NULL UNIQUE REFERENCES posts(id) ON DELETE CASCADE,
    status               VARCHAR(16) NOT NULL DEFAULT 'pending',  -- pending|approved|rejected
    submitted_by_user_id TEXT NOT NULL REFERENCES users(id),
    decided_by_user_id   TEXT REFERENCES users(id),
    decided_at           TIMESTAMP WITH TIME ZONE,
    note                 TEXT,
    created_at           TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at           TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_post_approvals_post ON post_approvals(post_id);
CREATE INDEX IF NOT EXISTS ix_posts_template_name  ON posts(template_name);
CREATE INDEX IF NOT EXISTS ix_posts_created_at_id  ON posts(created_at, id);
CREATE INDEX IF NOT EXISTS idx_posts_is_deleted    ON posts(is_deleted);
CREATE INDEX IF NOT EXISTS idx_posts_deleted_at    ON posts(deleted_at);

CREATE TABLE IF NOT EXISTS deliverables (
    id          TEXT PRIMARY KEY,
    project_id  TEXT REFERENCES projects(id),
    client_id   TEXT NOT NULL REFERENCES clients(id),
    run_id      TEXT REFERENCES runs(id),
    format      VARCHAR(50) NOT NULL,
    path        VARCHAR(500) NOT NULL,
    status      VARCHAR(50) NOT NULL DEFAULT 'draft',
    created_at  TIMESTAMP WITH TIME ZONE DEFAULT now(),
    delivered_at TIMESTAMP WITH TIME ZONE,
    proof_url   VARCHAR(500),
    proof_notes VARCHAR(500),
    checksum    VARCHAR(255),
    file_size_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS idx_deliverables_project_id    ON deliverables(project_id);
CREATE INDEX IF NOT EXISTS idx_deliverables_client_id     ON deliverables(client_id);
CREATE INDEX IF NOT EXISTS idx_deliverables_run_id        ON deliverables(run_id);
CREATE INDEX IF NOT EXISTS idx_deliverables_status        ON deliverables(status);
CREATE INDEX IF NOT EXISTS ix_deliverables_client_status  ON deliverables(client_id, status);
CREATE INDEX IF NOT EXISTS ix_deliverables_project_status ON deliverables(project_id, status);
CREATE INDEX IF NOT EXISTS ix_deliverables_created_at_id  ON deliverables(created_at, id);
CREATE INDEX IF NOT EXISTS idx_deliverables_file_size     ON deliverables(file_size_bytes);

-- ── Research and trends ───────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS research_results (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL REFERENCES users(id),
    client_id            TEXT NOT NULL REFERENCES clients(id),
    project_id           TEXT REFERENCES projects(id),
    tool_name            VARCHAR(255) NOT NULL,
    tool_label           VARCHAR(255),
    tool_price           NUMERIC,
    params               JSONB,
    outputs              JSONB,
    data                 JSONB,
    status               VARCHAR(50) DEFAULT 'completed',
    error_message        TEXT,
    duration_seconds     NUMERIC,
    input_tokens         INTEGER,
    output_tokens        INTEGER,
    cache_creation_tokens INTEGER,
    cache_read_tokens    INTEGER,
    actual_cost_usd      NUMERIC,
    cache_key            VARCHAR(255),
    is_cached_result     BOOLEAN DEFAULT false,
    created_at           TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at           TIMESTAMP WITH TIME ZONE,
    deleted_at           TIMESTAMP WITH TIME ZONE,
    is_deleted           BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_results_user_id    ON research_results(user_id);
CREATE INDEX IF NOT EXISTS idx_research_results_client_id  ON research_results(client_id);
CREATE INDEX IF NOT EXISTS idx_research_results_project_id ON research_results(project_id);
CREATE INDEX IF NOT EXISTS idx_research_results_tool_name  ON research_results(tool_name);
CREATE INDEX IF NOT EXISTS idx_research_results_status     ON research_results(status);
CREATE INDEX IF NOT EXISTS idx_research_results_cache_key  ON research_results(cache_key);
CREATE INDEX IF NOT EXISTS ix_research_project_created     ON research_results(project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_research_client_created      ON research_results(client_id, created_at);
CREATE INDEX IF NOT EXISTS idx_research_results_is_deleted ON research_results(is_deleted);

CREATE TABLE IF NOT EXISTS trends_searches (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    client_id   TEXT REFERENCES clients(id),
    project_id  TEXT REFERENCES projects(id),
    keywords    JSONB NOT NULL,
    timeframe   VARCHAR(50) DEFAULT 'today 12-m',
    geo         VARCHAR(100) DEFAULT '',
    category    INTEGER DEFAULT 0,
    search_type VARCHAR(50) DEFAULT 'interest_over_time',
    status      VARCHAR(50) DEFAULT 'completed',
    error_message TEXT,
    created_at  TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at  TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_trends_searches_user_id    ON trends_searches(user_id);
CREATE INDEX IF NOT EXISTS idx_trends_searches_client_id  ON trends_searches(client_id);
CREATE INDEX IF NOT EXISTS idx_trends_searches_project_id ON trends_searches(project_id);

CREATE TABLE IF NOT EXISTS trends_interest_data (
    id             TEXT PRIMARY KEY,
    search_id      TEXT NOT NULL REFERENCES trends_searches(id) ON DELETE CASCADE,
    keyword        VARCHAR(255) NOT NULL,
    date           TIMESTAMP WITH TIME ZONE NOT NULL,
    interest_value INTEGER NOT NULL,
    is_partial     BOOLEAN DEFAULT false
);
CREATE INDEX IF NOT EXISTS idx_trends_interest_search_id ON trends_interest_data(search_id);
CREATE INDEX IF NOT EXISTS idx_trends_interest_keyword   ON trends_interest_data(keyword);
CREATE INDEX IF NOT EXISTS idx_trends_interest_date      ON trends_interest_data(date);

CREATE TABLE IF NOT EXISTS trends_related_queries (
    id             TEXT PRIMARY KEY,
    search_id      TEXT NOT NULL REFERENCES trends_searches(id) ON DELETE CASCADE,
    source_keyword VARCHAR(255) NOT NULL,
    query          VARCHAR(500) NOT NULL,
    query_type     VARCHAR(20) NOT NULL,
    value          NUMERIC
);
CREATE INDEX IF NOT EXISTS idx_trends_related_search_id ON trends_related_queries(search_id);

CREATE TABLE IF NOT EXISTS trends_keyword_insights (
    id                    TEXT PRIMARY KEY,
    client_id             TEXT REFERENCES clients(id),
    project_id            TEXT REFERENCES projects(id),
    keyword               VARCHAR(255) NOT NULL,
    avg_interest          NUMERIC,
    max_interest          NUMERIC,
    min_interest          NUMERIC,
    trend_direction       VARCHAR(50),
    trend_strength        NUMERIC,
    is_seasonal           BOOLEAN DEFAULT false,
    peak_months           JSONB,
    content_recommendation TEXT,
    priority_score        NUMERIC,
    last_updated          TIMESTAMP WITH TIME ZONE DEFAULT now(),
    data_points_count     INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_trends_insights_client_id  ON trends_keyword_insights(client_id);
CREATE INDEX IF NOT EXISTS idx_trends_insights_project_id ON trends_keyword_insights(project_id);
CREATE INDEX IF NOT EXISTS idx_trends_insights_keyword    ON trends_keyword_insights(keyword);

-- ── Stories ───────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS mined_stories (
    id                TEXT PRIMARY KEY,
    client_id         TEXT NOT NULL REFERENCES clients(id),
    project_id        TEXT REFERENCES projects(id),
    user_id           TEXT NOT NULL REFERENCES users(id),
    story_type        VARCHAR(100),
    title             VARCHAR(200),
    summary           TEXT,
    full_story        JSONB,
    key_metrics       JSONB,
    emotional_hook    TEXT,
    eligible_templates JSONB,
    source            VARCHAR(100),
    created_at        TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at        TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_mined_stories_client_id  ON mined_stories(client_id);
CREATE INDEX IF NOT EXISTS idx_mined_stories_project_id ON mined_stories(project_id);
CREATE INDEX IF NOT EXISTS idx_mined_stories_user_id    ON mined_stories(user_id);

CREATE TABLE IF NOT EXISTS story_usage (
    id            TEXT PRIMARY KEY,
    story_id      TEXT NOT NULL REFERENCES mined_stories(id),
    post_id       TEXT NOT NULL REFERENCES posts(id),
    template_id   INTEGER,
    template_name VARCHAR(100),
    project_id    TEXT REFERENCES projects(id),
    platform      VARCHAR(50),
    usage_type    VARCHAR(50),
    used_at       TIMESTAMP WITH TIME ZONE DEFAULT now(),
    CONSTRAINT uix_story_template_project UNIQUE (story_id, template_name, project_id)
);
CREATE INDEX IF NOT EXISTS idx_story_usage_story_id      ON story_usage(story_id);
CREATE INDEX IF NOT EXISTS idx_story_usage_post_id       ON story_usage(post_id);
CREATE INDEX IF NOT EXISTS idx_story_usage_template_name ON story_usage(template_name);
CREATE INDEX IF NOT EXISTS idx_story_usage_project_id    ON story_usage(project_id);

-- ── Financial ─────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS credit_transactions (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES users(id),
    amount           INTEGER NOT NULL,
    transaction_type VARCHAR(50) NOT NULL,
    description      TEXT,
    reference_id     VARCHAR(255),
    reference_type   VARCHAR(50),
    created_at       TIMESTAMP WITH TIME ZONE DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_credit_tx_user_id      ON credit_transactions(user_id);
CREATE INDEX IF NOT EXISTS idx_credit_tx_created_at   ON credit_transactions(created_at);
CREATE INDEX IF NOT EXISTS idx_credit_tx_reference_id ON credit_transactions(reference_id);

-- Credit lots (S-01.4b): per-grant credits with expiry, drawn down FEFO.
-- Subscription allowance rolls over 30 days then expires; top-ups never expire.
-- users.credit_balance is kept as a cached sum of live remaining.
CREATE TABLE IF NOT EXISTS credit_lots (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id),
    source     VARCHAR(32) NOT NULL,   -- allowance|topup|trial|refund|admin|migration
    amount     INTEGER NOT NULL,
    remaining  INTEGER NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE,  -- NULL = never expires
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credit_lots_user_id    ON credit_lots(user_id);
CREATE INDEX IF NOT EXISTS idx_credit_lots_expires_at ON credit_lots(expires_at);
CREATE INDEX IF NOT EXISTS idx_credit_lots_created_at ON credit_lots(created_at);

CREATE TABLE IF NOT EXISTS stripe_customers (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL UNIQUE REFERENCES users(id),
    stripe_customer_id VARCHAR(255) NOT NULL UNIQUE,
    created_at         TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at         TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_stripe_customers_user_id            ON stripe_customers(user_id);
CREATE INDEX IF NOT EXISTS idx_stripe_customers_stripe_customer_id ON stripe_customers(stripe_customer_id);

CREATE TABLE IF NOT EXISTS stripe_payments (
    id                    TEXT PRIMARY KEY,
    user_id               TEXT NOT NULL REFERENCES users(id),
    stripe_session_id     VARCHAR(255) NOT NULL UNIQUE,
    stripe_payment_intent VARCHAR(255),
    package_id            TEXT REFERENCES credit_packages(id),
    amount_usd            NUMERIC,
    credits               INTEGER,
    status                VARCHAR(50) NOT NULL DEFAULT 'pending',
    credit_transaction_id VARCHAR(255),
    metadata_json         TEXT,
    created_at            TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at            TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_stripe_payments_user_id               ON stripe_payments(user_id);
CREATE INDEX IF NOT EXISTS idx_stripe_payments_stripe_session_id     ON stripe_payments(stripe_session_id);
CREATE INDEX IF NOT EXISTS idx_stripe_payments_stripe_payment_intent ON stripe_payments(stripe_payment_intent);

-- ── App config and audit ──────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS communications (
    id         BIGSERIAL PRIMARY KEY,
    client_id  TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL REFERENCES users(id),
    type       VARCHAR(50) NOT NULL,
    subject    VARCHAR(255) NOT NULL,
    content    TEXT,
    direction  VARCHAR(50),
    duration   VARCHAR(50),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_communications_client_id ON communications(client_id);
CREATE INDEX IF NOT EXISTS idx_communications_user_id   ON communications(user_id);

CREATE TABLE IF NOT EXISTS settings (
    id           BIGSERIAL PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id),
    key          VARCHAR(100) NOT NULL,
    value        TEXT,
    category     VARCHAR(50) NOT NULL,
    is_encrypted BOOLEAN DEFAULT false,
    created_at   TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at   TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_settings_user_id  ON settings(user_id);
CREATE INDEX IF NOT EXISTS idx_settings_key      ON settings(key);
CREATE INDEX IF NOT EXISTS idx_settings_category ON settings(category);

-- Instance-global config (S-01.4a): singleton key/value, NOT per-user. Written
-- at runtime by the control plane (plan tier, account state, CORS, canonical
-- domain) so changes take effect without a redeploy. No owner concept by design.
CREATE TABLE IF NOT EXISTS instance_config (
    key          VARCHAR(100) PRIMARY KEY,
    value        TEXT,
    is_encrypted BOOLEAN DEFAULT false NOT NULL,
    created_at   TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at   TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id            TEXT PRIMARY KEY,
    user_id       TEXT,
    user_email    VARCHAR(255),
    user_name     VARCHAR(255),
    action        VARCHAR(255) NOT NULL,
    action_type   VARCHAR(50) NOT NULL,
    resource_type VARCHAR(50) NOT NULL,
    resource_id   VARCHAR(255),
    resource_name VARCHAR(255),
    details       TEXT,
    ip_address    VARCHAR(45),
    status        VARCHAR(50) NOT NULL DEFAULT 'success',
    extra_metadata JSONB,
    created_at    TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_log_user_id     ON audit_log(user_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_resource_id ON audit_log(resource_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_created_at  ON audit_log(created_at);

CREATE TABLE IF NOT EXISTS deletion_audit_log (
    id                   TEXT PRIMARY KEY,
    deleted_by_user_id   VARCHAR(255) NOT NULL,
    resource_type        VARCHAR(50) NOT NULL,
    resource_id          VARCHAR(255) NOT NULL,
    resource_name        VARCHAR(255),
    deletion_type        VARCHAR(50) NOT NULL,
    deleted_at           TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    projects_deleted     INTEGER,
    records_deleted      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_deletion_audit_deleted_by ON deletion_audit_log(deleted_by_user_id);
CREATE INDEX IF NOT EXISTS idx_deletion_audit_resource   ON deletion_audit_log(resource_id);

-- ── Session/token revocation store (GAP-AUTH-03) ──────────────────────────────
-- kind="jti": subject is a token jti (kill one token). kind="user": subject is a
-- user_id and revoked_at is a cutoff (kill all tokens issued before it).
CREATE TABLE IF NOT EXISTS revoked_tokens (
    id          TEXT PRIMARY KEY,
    kind        VARCHAR(16) NOT NULL,
    subject     VARCHAR(255) NOT NULL,
    user_id     VARCHAR(255),
    token_type  VARCHAR(16),
    reason      TEXT,
    revoked_at  TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    expires_at  TIMESTAMP WITH TIME ZONE,
    CONSTRAINT uq_revoked_tokens_kind_subject UNIQUE (kind, subject)
);
CREATE INDEX IF NOT EXISTS idx_revoked_tokens_kind_subject ON revoked_tokens(kind, subject);
CREATE INDEX IF NOT EXISTS idx_revoked_tokens_user_id      ON revoked_tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_revoked_tokens_expires_at   ON revoked_tokens(expires_at);

-- ── AI assistant conversations ────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS conversations (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id),
    title         VARCHAR(255),
    page_context  VARCHAR(100),
    created_at    TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at    TIMESTAMP WITH TIME ZONE DEFAULT now(),
    deleted_at    TIMESTAMP WITH TIME ZONE,
    is_deleted    BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_user_id      ON conversations(user_id);
CREATE INDEX IF NOT EXISTS ix_conversations_user_updated  ON conversations(user_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_conversations_is_deleted   ON conversations(is_deleted);
CREATE INDEX IF NOT EXISTS idx_conversations_deleted_at   ON conversations(deleted_at);

CREATE TABLE IF NOT EXISTS messages (
    id               TEXT PRIMARY KEY,
    conversation_id  TEXT NOT NULL REFERENCES conversations(id),
    role             VARCHAR(20) NOT NULL,
    content          TEXT,
    tool_calls       JSONB,
    tool_call_id     VARCHAR(255),
    cost_usd         NUMERIC,
    created_at       TIMESTAMP WITH TIME ZONE DEFAULT now(),
    deleted_at       TIMESTAMP WITH TIME ZONE,
    is_deleted       BOOLEAN DEFAULT false NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_id      ON messages(conversation_id);
CREATE INDEX IF NOT EXISTS ix_messages_conversation_created  ON messages(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_is_deleted           ON messages(is_deleted);
CREATE INDEX IF NOT EXISTS idx_messages_deleted_at           ON messages(deleted_at);

-- ── Phase 10: Multi-Platform Distribution ─────────────────────────────────────

CREATE TABLE IF NOT EXISTS platform_credentials (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    client_id         TEXT REFERENCES clients(id),
    platform          VARCHAR(50) NOT NULL,
    access_token      TEXT NOT NULL,           -- Fernet-encrypted
    refresh_token     TEXT,                    -- Fernet-encrypted
    token_expires_at  TIMESTAMP WITH TIME ZONE,
    account_ref       VARCHAR(255),
    display_name      VARCHAR(255),
    is_active         BOOLEAN DEFAULT true NOT NULL,
    created_at        TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at        TIMESTAMP WITH TIME ZONE,
    CONSTRAINT uq_platform_credential UNIQUE (user_id, client_id, platform)
);
CREATE INDEX IF NOT EXISTS idx_platform_credentials_user_id   ON platform_credentials(user_id);
CREATE INDEX IF NOT EXISTS idx_platform_credentials_client_id ON platform_credentials(client_id);

CREATE TABLE IF NOT EXISTS scheduled_posts (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    project_id        TEXT REFERENCES projects(id),
    client_id         TEXT REFERENCES clients(id),
    post_id           TEXT REFERENCES posts(id),
    platform          VARCHAR(50) NOT NULL,
    content           TEXT NOT NULL,
    media_url         VARCHAR(500),
    scheduled_for     TIMESTAMP WITH TIME ZONE NOT NULL,
    status            VARCHAR(20) NOT NULL DEFAULT 'pending',
    posted_at         TIMESTAMP WITH TIME ZONE,
    platform_post_id  VARCHAR(255),
    platform_url      VARCHAR(500),
    error_message     TEXT,
    retry_count       INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMP WITH TIME ZONE DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_scheduled_posts_user_id       ON scheduled_posts(user_id);
CREATE INDEX IF NOT EXISTS idx_scheduled_posts_project_id    ON scheduled_posts(project_id);
CREATE INDEX IF NOT EXISTS idx_scheduled_posts_client_id     ON scheduled_posts(client_id);
CREATE INDEX IF NOT EXISTS ix_scheduled_posts_status_time    ON scheduled_posts(status, scheduled_for);

CREATE TABLE IF NOT EXISTS posted_content (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    scheduled_post_id TEXT NOT NULL REFERENCES scheduled_posts(id),
    platform          VARCHAR(50) NOT NULL,
    platform_post_id  VARCHAR(255) NOT NULL,
    platform_url      VARCHAR(500),
    content_hash      VARCHAR(64),
    posted_at         TIMESTAMP WITH TIME ZONE DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_posted_content_user_id     ON posted_content(user_id);
CREATE INDEX IF NOT EXISTS idx_posted_content_scheduled   ON posted_content(scheduled_post_id);
CREATE INDEX IF NOT EXISTS idx_posted_content_hash        ON posted_content(content_hash);

-- ── Phase 11: Multi-Platform Analytics ────────────────────────────────────────

CREATE TABLE IF NOT EXISTS post_metrics (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL REFERENCES users(id),
    posted_content_id  TEXT REFERENCES posted_content(id),
    scheduled_post_id  TEXT REFERENCES scheduled_posts(id),
    platform           VARCHAR(50) NOT NULL,
    template_name      VARCHAR(255),
    metric_date        DATE NOT NULL,
    likes              INTEGER NOT NULL DEFAULT 0,
    comments           INTEGER NOT NULL DEFAULT 0,
    shares             INTEGER NOT NULL DEFAULT 0,
    impressions        INTEGER NOT NULL DEFAULT 0,
    reach              INTEGER NOT NULL DEFAULT 0,
    collected_at       TIMESTAMP WITH TIME ZONE DEFAULT now(),
    CONSTRAINT uq_post_metric_day UNIQUE (posted_content_id, metric_date)
);
CREATE INDEX IF NOT EXISTS idx_post_metrics_user_id   ON post_metrics(user_id);
CREATE INDEX IF NOT EXISTS idx_post_metrics_posted    ON post_metrics(posted_content_id);
CREATE INDEX IF NOT EXISTS idx_post_metrics_platform  ON post_metrics(platform);
CREATE INDEX IF NOT EXISTS idx_post_metrics_date      ON post_metrics(metric_date);

-- ── Phase 12: Media Generation (audio + video) ────────────────────────────────

CREATE TABLE IF NOT EXISTS media_jobs (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    client_id         TEXT REFERENCES clients(id),
    project_id        TEXT REFERENCES projects(id),
    pipeline          VARCHAR(50),
    pipeline_run_id   TEXT,                     -- groups all stages of one DAG run (fan-in pipelines)
    stage_index       INTEGER NOT NULL DEFAULT 0,
    parent_job_id     TEXT,                     -- self-referential chain (not FK, avoids create-order cycles)
    kind              VARCHAR(50) NOT NULL,
    provider          VARCHAR(50) NOT NULL,
    status            VARCHAR(30) NOT NULL DEFAULT 'queued',
    external_id       VARCHAR(255),             -- provider job id (async handle)
    input_json        TEXT,
    output_asset_id   TEXT,
    cost_cents        INTEGER NOT NULL DEFAULT 0,
    error_message     TEXT,
    retry_count       INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMP WITH TIME ZONE DEFAULT now(),
    updated_at        TIMESTAMP WITH TIME ZONE
);
CREATE INDEX IF NOT EXISTS idx_media_jobs_user_id     ON media_jobs(user_id);
CREATE INDEX IF NOT EXISTS idx_media_jobs_run          ON media_jobs(pipeline_run_id);
CREATE INDEX IF NOT EXISTS idx_media_jobs_client_id   ON media_jobs(client_id);
CREATE INDEX IF NOT EXISTS idx_media_jobs_project_id  ON media_jobs(project_id);
CREATE INDEX IF NOT EXISTS idx_media_jobs_parent      ON media_jobs(parent_job_id);
CREATE INDEX IF NOT EXISTS idx_media_jobs_external    ON media_jobs(external_id);
CREATE INDEX IF NOT EXISTS ix_media_jobs_status       ON media_jobs(status);

CREATE TABLE IF NOT EXISTS media_assets (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL REFERENCES users(id),
    job_id            TEXT NOT NULL REFERENCES media_jobs(id),
    kind              VARCHAR(50) NOT NULL,     -- audio | clip | video | final
    url               VARCHAR(1000) NOT NULL,
    duration_s        INTEGER,
    mime              VARCHAR(100),
    bytes             INTEGER,
    content_hash      VARCHAR(64),
    created_at        TIMESTAMP WITH TIME ZONE DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_media_assets_user_id   ON media_assets(user_id);
CREATE INDEX IF NOT EXISTS idx_media_assets_job_id    ON media_assets(job_id);
CREATE INDEX IF NOT EXISTS idx_media_assets_hash      ON media_assets(content_hash);

-- ── Row Level Security: deny-all defense-in-depth ─────────────────────────────
-- The application connects as the `postgres` role (rolbypassrls = true), so these
-- statements do NOT affect the backend — it never evaluates RLS policies.
-- They exist purely to close the Supabase anon/authenticated key path: with RLS
-- enabled and NO policies, those roles get zero access. If the anon key is ever
-- exposed, the database is not readable/writable through it.
-- Auth is enforced in FastAPI, not Supabase Auth, so no permissive policies are
-- needed. To scope per-user later, add policies here (that also enables the
-- authenticated role path). Keep this block in sync with the tables above.
ALTER TABLE schema_versions       ENABLE ROW LEVEL SECURITY;
ALTER TABLE users                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_packages       ENABLE ROW LEVEL SECURITY;
ALTER TABLE api_calls             ENABLE ROW LEVEL SECURITY;
ALTER TABLE budget_alerts         ENABLE ROW LEVEL SECURITY;
ALTER TABLE clients               ENABLE ROW LEVEL SECURITY;
ALTER TABLE client_keywords       ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects              ENABLE ROW LEVEL SECURITY;
ALTER TABLE briefs                ENABLE ROW LEVEL SECURITY;
ALTER TABLE runs                  ENABLE ROW LEVEL SECURITY;
ALTER TABLE posts                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE deliverables          ENABLE ROW LEVEL SECURITY;
ALTER TABLE research_results      ENABLE ROW LEVEL SECURITY;
ALTER TABLE trends_searches       ENABLE ROW LEVEL SECURITY;
ALTER TABLE trends_interest_data  ENABLE ROW LEVEL SECURITY;
ALTER TABLE trends_related_queries ENABLE ROW LEVEL SECURITY;
ALTER TABLE trends_keyword_insights ENABLE ROW LEVEL SECURITY;
ALTER TABLE mined_stories         ENABLE ROW LEVEL SECURITY;
ALTER TABLE story_usage           ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_transactions   ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_lots           ENABLE ROW LEVEL SECURITY;
ALTER TABLE stripe_customers      ENABLE ROW LEVEL SECURITY;
ALTER TABLE stripe_payments       ENABLE ROW LEVEL SECURITY;
ALTER TABLE communications        ENABLE ROW LEVEL SECURITY;
ALTER TABLE settings              ENABLE ROW LEVEL SECURITY;
ALTER TABLE instance_config       ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log             ENABLE ROW LEVEL SECURITY;
ALTER TABLE deletion_audit_log    ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversations         ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages              ENABLE ROW LEVEL SECURITY;
ALTER TABLE platform_credentials  ENABLE ROW LEVEL SECURITY;
ALTER TABLE scheduled_posts       ENABLE ROW LEVEL SECURITY;
ALTER TABLE posted_content        ENABLE ROW LEVEL SECURITY;
ALTER TABLE post_metrics          ENABLE ROW LEVEL SECURITY;
ALTER TABLE media_jobs            ENABLE ROW LEVEL SECURITY;
ALTER TABLE media_assets          ENABLE ROW LEVEL SECURITY;
ALTER TABLE revoked_tokens        ENABLE ROW LEVEL SECURITY;
ALTER TABLE teams                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE team_members          ENABLE ROW LEVEL SECURITY;
ALTER TABLE comments              ENABLE ROW LEVEL SECURITY;
ALTER TABLE post_approvals        ENABLE ROW LEVEL SECURITY;

-- ── Foreign-key indexes (AUDIT-01 / P4, 2026-08-10) ───────────────────────────
-- Postgres does NOT auto-index foreign keys (only the referenced primary key), so
-- an unindexed FK means a sequential scan on every join AND on every cascading
-- delete of the parent row.
CREATE INDEX IF NOT EXISTS ix_scheduled_posts_post_id        ON scheduled_posts(post_id);
CREATE INDEX IF NOT EXISTS ix_post_approvals_submitted_by    ON post_approvals(submitted_by_user_id);
CREATE INDEX IF NOT EXISTS ix_post_approvals_decided_by      ON post_approvals(decided_by_user_id);
CREATE INDEX IF NOT EXISTS ix_client_keywords_research_id    ON client_keywords(research_result_id);
CREATE INDEX IF NOT EXISTS ix_communications_client_id       ON communications(client_id);
CREATE INDEX IF NOT EXISTS ix_communications_user_id         ON communications(user_id);
CREATE INDEX IF NOT EXISTS ix_stripe_payments_package_id     ON stripe_payments(package_id);

-- ── Schema version ────────────────────────────────────────────────────────────
-- v2 (2026-07-19): deny-all RLS on all tables + idx_deliverables_file_size
-- v3 (2026-08-10): foreign-key indexes (AUDIT-01 / P4)
INSERT INTO schema_versions (version) VALUES (1), (2), (3) ON CONFLICT DO NOTHING;
