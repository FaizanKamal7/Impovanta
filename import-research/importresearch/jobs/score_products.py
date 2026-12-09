"""Job 4: apply the scoring model and write a ranked list (free, no external calls)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from importresearch.scoring import Product, score_all

TITLE = "Score products"
DESCRIPTION = "Hard filters + weighted score, weekly top-10 shortlist (no cost)."
PAID = False


def estimate(conn, cfg) -> dict:
    n = conn.execute("SELECT count(*) AS n FROM products").fetchone()["n"]
    return {"items": n, "usd": 0.0, "what": f"{n} products"}


def _num(v, cast=float):
    return None if v is None else cast(v)


def load_products(conn) -> list[Product]:
    rows = conn.execute(
        """SELECT p.*, i.landed_cost_eur, i.packed_weight_kg, i.supplier_count,
                  i.anti_dumping_duty, i.seasonality, COALESCE(i.restricted, 'auto') AS restricted,
                  fx.fixable_reviews
           FROM products p
           LEFT JOIN product_inputs i ON i.asin = p.asin
           LEFT JOIN LATERAL (
               SELECT count(DISTINCT m.review_id) AS fixable_reviews
               FROM review_themes t JOIN review_theme_members m ON m.theme_id = t.id
               WHERE t.asin = p.asin AND t.fixable
           ) fx ON TRUE
           ORDER BY p.asin"""
    ).fetchall()
    products = []
    for r in rows:
        analysed = r["themes_analysed_at"] is not None and (r["themes_reviews_analysed"] or 0) > 0
        products.append(Product(
            asin=r["asin"],
            title=r["title"] or "",
            brand=r["brand"] or "",
            keyword=r["keyword"] or "",
            category=r["category"] or "",
            price_eur=_num(r["price_eur"]),
            ratings_count=_num(r["ratings_count"], int),
            stars_breakdown=r["stars_breakdown"],
            landed_cost_eur=_num(r["landed_cost_eur"]),
            packed_weight_kg=_num(r["packed_weight_kg"]),
            supplier_count=_num(r["supplier_count"], int),
            anti_dumping_duty=r["anti_dumping_duty"],
            seasonality=_num(r["seasonality"]),
            restricted=r["restricted"],
            critical_reviews=int(r["themes_reviews_analysed"] or 0),
            fixable_reviews=int(r["fixable_reviews"] or 0) if analysed else None,
        ))
    return products


def run(ctx) -> None:
    scfg = ctx.cfg["scoring"]
    products = load_products(ctx.conn)
    if not products:
        ctx.log("No products yet - run collect_products or seed the database first.")
        return
    ctx.progress(0, len(products))
    results = score_all(products, scfg)

    now = datetime.now(timezone.utc)
    iso = now.isocalendar()
    week = f"{iso.year}-W{iso.week:02d}"
    weights = scfg["weights"]
    rows = []
    for r in results:
        factors = {k: {**asdict(v), "score": round(v.score, 3), "weight": weights.get(k, 0)}
                   for k, v in r.factors.items()}
        rows.append((ctx.run_id, r.asin, week, r.total, r.rank, r.excluded, r.shortlisted,
                     r.flagged, Jsonb([asdict(f) for f in r.filters]), Jsonb(factors),
                     Jsonb(r.needs_data)))
    with ctx.conn.transaction():
        with ctx.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO product_scores (run_id, asin, week, total, rank, excluded, shortlisted,
                                               flagged, filters, factors, needs_data)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                rows)
    ctx.progress(len(products), len(products))

    ranked = [r for r in results if not r.excluded]
    flagged = [r for r in ranked if r.flagged]
    ctx.log(f"{week}: {len(ranked)} ranked, {len(results) - len(ranked)} excluded, "
            f"{len(flagged)} flagged for manual review (score >= {scfg['review_flag_score']}).")
    for r in ranked[: int(scfg["shortlist_size"])]:
        ctx.log(f"  #{r.rank} {r.asin} {r.total}{' FLAG' if r.flagged else ''}")
