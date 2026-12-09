-- import-research schema. Idempotent: safe to run on every start.

CREATE TABLE IF NOT EXISTS job_runs (
    id                  BIGSERIAL PRIMARY KEY,
    job_name            TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    trigger             TEXT NOT NULL DEFAULT 'manual',      -- manual | schedule | cli
    approved_budget_usd NUMERIC(10, 2),                      -- max spend approved for this run
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ,
    items_done          INTEGER NOT NULL DEFAULT 0,
    items_total         INTEGER,
    estimated_cost_usd  NUMERIC(10, 4) NOT NULL DEFAULT 0,
    error               TEXT,
    log_tail            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS job_runs_job_created ON job_runs (job_name, created_at DESC);
CREATE INDEX IF NOT EXISTS job_runs_status ON job_runs (status);

CREATE TABLE IF NOT EXISTS products (
    asin                  TEXT PRIMARY KEY,
    keyword               TEXT,
    title                 TEXT,
    brand                 TEXT,
    price_eur             NUMERIC(10, 2),
    stars                 NUMERIC(3, 2),
    ratings_count         INTEGER,
    stars_breakdown       JSONB,
    category              TEXT,
    url                   TEXT,
    first_seen            TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen             TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviews_collected_at  TIMESTAMPTZ,
    themes_analysed_at    TIMESTAMPTZ,
    themes_reviews_analysed INTEGER,
    run_id                BIGINT
);

-- Manual inputs from the dashboard (factors that have no data source yet).
CREATE TABLE IF NOT EXISTS product_inputs (
    asin               TEXT PRIMARY KEY REFERENCES products (asin) ON DELETE CASCADE,
    landed_cost_eur    NUMERIC(10, 2),
    packed_weight_kg   NUMERIC(6, 3),
    supplier_count     INTEGER,          -- suppliers with MOQ <= threshold
    anti_dumping_duty  BOOLEAN,          -- NULL = not checked yet
    seasonality        NUMERIC(3, 2),    -- 0..1, 1 = steady all year
    restricted         TEXT NOT NULL DEFAULT 'auto' CHECK (restricted IN ('auto', 'ok', 'excluded')),
    notes              TEXT,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS reviews (
    id            BIGSERIAL PRIMARY KEY,
    asin          TEXT NOT NULL,
    rating        INTEGER,
    title         TEXT,
    text          TEXT,
    review_date   TEXT,
    verified      BOOLEAN,
    helpful       TEXT,
    variant       TEXT,
    review_key    TEXT NOT NULL UNIQUE,
    collected_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id        BIGINT
);
CREATE INDEX IF NOT EXISTS reviews_asin ON reviews (asin);

CREATE TABLE IF NOT EXISTS review_themes (
    id            BIGSERIAL PRIMARY KEY,
    asin          TEXT NOT NULL,
    theme         TEXT NOT NULL,
    description   TEXT,
    review_count  INTEGER NOT NULL,
    share         NUMERIC(5, 4) NOT NULL,   -- share of the product's analysed critical reviews
    fixable       BOOLEAN NOT NULL,
    fix_idea      TEXT,
    reviews_analysed INTEGER NOT NULL,
    model         TEXT,
    analysed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id        BIGINT
);
CREATE INDEX IF NOT EXISTS review_themes_asin ON review_themes (asin);

CREATE TABLE IF NOT EXISTS review_theme_members (
    theme_id   BIGINT NOT NULL REFERENCES review_themes (id) ON DELETE CASCADE,
    review_id  BIGINT NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    PRIMARY KEY (theme_id, review_id)
);

CREATE TABLE IF NOT EXISTS product_scores (
    run_id       BIGINT NOT NULL,
    asin         TEXT NOT NULL,
    week         TEXT NOT NULL,             -- ISO week, e.g. 2026-W50
    total        NUMERIC(5, 1) NOT NULL,
    rank         INTEGER,                   -- NULL when excluded
    excluded     BOOLEAN NOT NULL,
    shortlisted  BOOLEAN NOT NULL,
    flagged      BOOLEAN NOT NULL,          -- score >= review flag -> manual review
    filters      JSONB NOT NULL,            -- [{name, status, reason}]
    factors      JSONB NOT NULL,            -- {factor: {score, reason, known, weight}}
    needs_data   JSONB NOT NULL DEFAULT '[]',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, asin)
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
