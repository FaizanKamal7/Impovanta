"""Postgres access (psycopg 3, plain SQL)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = Path(__file__).with_name("schema.sql")
_SCHEMA_LOCK = 7_301_001  # advisory lock id so parallel starts don't race on CREATE TABLE


def connect() -> psycopg.Connection:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(url, row_factory=dict_row, autocommit=True)


def init_schema(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_lock(%s)", (_SCHEMA_LOCK,))
    try:
        conn.execute(SCHEMA.read_text(encoding="utf-8"))
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_SCHEMA_LOCK,))


# ---------------------------------------------------------------- settings overrides

def get_overrides(conn) -> dict:
    row = conn.execute("SELECT value FROM settings WHERE key = 'overrides'").fetchone()
    return row["value"] if row else {}


def save_overrides(conn, overrides: dict) -> None:
    conn.execute(
        """INSERT INTO settings (key, value, updated_at) VALUES ('overrides', %s, now())
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (Jsonb(overrides),),
    )


def clear_overrides(conn) -> None:
    conn.execute("DELETE FROM settings WHERE key = 'overrides'")


# ---------------------------------------------------------------- job runs

def reap_stale_runs(conn, running_minutes: int = 15, queued_minutes: int = 30) -> None:
    """Mark runs whose container disappeared as failed so the dashboard doesn't spin forever."""
    conn.execute(
        """UPDATE job_runs SET status = 'failed', finished_at = now(),
                  error = COALESCE(error, 'No heartbeat for ' || %s::text || ' minutes - the job container stopped.')
           WHERE status = 'running'
             AND COALESCE(heartbeat_at, started_at, created_at) < now() - %s * interval '1 minute'""",
        (running_minutes, running_minutes),
    )
    conn.execute(
        """UPDATE job_runs SET status = 'failed', finished_at = now(),
                  error = COALESCE(error, 'Never started (queued for ' || %s::text || ' minutes).')
           WHERE status = 'queued' AND created_at < now() - %s * interval '1 minute'""",
        (queued_minutes, queued_minutes),
    )


def active_run(conn, job_name: str):
    return conn.execute(
        "SELECT * FROM job_runs WHERE job_name = %s AND status IN ('queued', 'running') "
        "ORDER BY id DESC LIMIT 1",
        (job_name,),
    ).fetchone()


# ---------------------------------------------------------------- products & reviews

def upsert_products(conn, rows: list[dict], run_id: int | None = None) -> int:
    sql = """
        INSERT INTO products (asin, keyword, title, brand, price_eur, stars, ratings_count,
                              stars_breakdown, category, url, run_id)
        VALUES (%(asin)s, %(keyword)s, %(title)s, %(brand)s, %(price_eur)s, %(stars)s,
                %(ratings_count)s, %(stars_breakdown)s, %(category)s, %(url)s, %(run_id)s)
        ON CONFLICT (asin) DO UPDATE SET
            keyword = COALESCE(NULLIF(EXCLUDED.keyword, ''), products.keyword),
            title = EXCLUDED.title,
            brand = EXCLUDED.brand,
            price_eur = COALESCE(EXCLUDED.price_eur, products.price_eur),
            stars = COALESCE(EXCLUDED.stars, products.stars),
            ratings_count = COALESCE(EXCLUDED.ratings_count, products.ratings_count),
            stars_breakdown = COALESCE(EXCLUDED.stars_breakdown, products.stars_breakdown),
            category = EXCLUDED.category,
            url = EXCLUDED.url,
            last_seen = now(),
            run_id = EXCLUDED.run_id
    """
    params = []
    for r in rows:
        params.append({
            "asin": r["asin"],
            "keyword": r.get("keyword") or "",
            "title": r.get("title") or "",
            "brand": r.get("brand") or "",
            "price_eur": r.get("price_eur"),
            "stars": r.get("stars"),
            "ratings_count": r.get("ratings_count"),
            "stars_breakdown": Jsonb(r["stars_breakdown"]) if r.get("stars_breakdown") else None,
            "category": r.get("category") or "",
            "url": r.get("url") or f"https://www.amazon.de/dp/{r['asin']}",
            "run_id": run_id,
        })
    if params:
        with conn.cursor() as cur:
            cur.executemany(sql, params)
    return len(params)


def review_key(asin: str, title: str | None, text: str | None, date: str | None) -> str:
    raw = "|".join([asin or "", title or "", text or "", date or ""])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def insert_reviews(conn, rows: list[dict], run_id: int | None = None) -> int:
    """Insert reviews, skipping duplicates. Returns the number of new reviews."""
    sql = """
        INSERT INTO reviews (asin, rating, title, text, review_date, verified, helpful, variant,
                             review_key, run_id)
        VALUES (%(asin)s, %(rating)s, %(title)s, %(text)s, %(review_date)s, %(verified)s,
                %(helpful)s, %(variant)s, %(review_key)s, %(run_id)s)
        ON CONFLICT (review_key) DO NOTHING
    """
    inserted = 0
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(sql, {
                "asin": r["asin"],
                "rating": r.get("rating"),
                "title": r.get("title") or "",
                "text": r.get("text") or "",
                "review_date": r.get("date") or "",
                "verified": r.get("verified"),
                "helpful": str(r.get("helpful") or ""),
                "variant": str(r.get("variant") or ""),
                "review_key": review_key(r["asin"], r.get("title"), r.get("text"), r.get("date")),
                "run_id": run_id,
            })
            inserted += cur.rowcount
    return inserted
