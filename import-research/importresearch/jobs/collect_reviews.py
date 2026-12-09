"""Job 2: products -> critical (1-3 star) reviews (refactor of reviews_step2.py)."""

from __future__ import annotations

from importresearch import apify_util, db

TITLE = "Collect reviews"
DESCRIPTION = "Critical (1-3 star) reviews per product (Apify junglee/amazon-reviews-scraper)."
PAID = True


def products_to_fetch(conn, cfg) -> list[str]:
    days = int(cfg["collect_reviews"]["refresh_after_days"])
    rows = conn.execute(
        """SELECT asin FROM products
           WHERE reviews_collected_at IS NULL
              OR reviews_collected_at < now() - %s * interval '1 day'
           ORDER BY last_seen DESC, asin""",
        (days,),
    ).fetchall()
    return [r["asin"] for r in rows]


def estimate(conn, cfg) -> dict:
    c = cfg["collect_reviews"]
    asins = products_to_fetch(conn, cfg)
    batches = -(-len(asins) // int(c["batch_size"])) if asins else 0
    max_reviews = len(asins) * int(c["max_reviews_per_product"])
    usd = (max_reviews * float(c["est_cost_per_1000_reviews_usd"]) / 1000
           + batches * float(c["est_cost_per_run_usd"]))
    return {"items": len(asins), "usd": round(usd, 2),
            "what": f"{len(asins)} products x up to {c['max_reviews_per_product']} reviews"}


def first(d: dict, *keys):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d.get(k)
    return ""


def parse_review(r: dict) -> dict | None:
    rating = first(r, "ratingScore", "rating")
    try:
        rating = int(float(rating)) if rating != "" else None
    except (TypeError, ValueError):
        rating = None
    if rating is not None and rating > 3:  # keep critical reviews only
        return None
    verified = first(r, "isVerified", "verified")
    return {
        "asin": first(r, "productAsin", "asin"),
        "rating": rating,
        "title": str(first(r, "reviewTitle", "title", "header")),
        "text": str(first(r, "reviewDescription", "text", "content")).replace("\n", " "),
        "date": str(first(r, "date", "reviewDate")),
        "verified": verified if isinstance(verified, bool) else None,
        "helpful": first(r, "reviewReaction", "helpfulCount", "helpful_count"),
        "variant": first(r, "variant", "variantAttributes"),
    }


def run(ctx) -> None:
    cfg = ctx.cfg
    c = cfg["collect_reviews"]
    asins = products_to_fetch(ctx.conn, cfg)
    if not asins:
        ctx.log("All products have recent reviews - nothing to do.")
        return
    est = estimate(ctx.conn, cfg)
    ctx.require_budget(est["usd"], est["what"])

    client = apify_util.get_client()
    batch_size, per_product = int(c["batch_size"]), int(c["max_reviews_per_product"])
    total, done, new_reviews, failed_batches = len(asins), 0, 0, 0
    ctx.progress(0, total)

    for i in range(0, total, batch_size):
        batch = asins[i:i + batch_size]
        ctx.check_spend()
        ctx.log(f"Reviews for products {i + 1}-{i + len(batch)} of {total}")

        def on_items(n, done=done, batch=batch):
            ctx.progress(done + min(len(batch) - 1, n // max(per_product, 1)), total)

        try:
            items = apify_util.run_actor(
                ctx, client, c["actor"],
                {
                    "productUrls": [{"url": f"https://www.amazon.de/dp/{a}"} for a in batch],
                    "maxReviews": per_product,
                    "filterByRatings": list(c["star_filter"]),
                },
                on_items=on_items,
                max_items=len(batch) * per_product,
                price_per_item_usd=float(c["est_cost_per_1000_reviews_usd"]) / 1000,
                timeout_minutes=int(c["timeout_minutes"]),
            )
        except RuntimeError as e:  # one failed batch should not lose the others
            failed_batches += 1
            ctx.log(f"Batch failed: {e}")
            done += len(batch)
            ctx.progress(done, total)
            continue

        rows = [r for r in (parse_review(it) for it in items) if r and r["asin"]]
        new_reviews += db.insert_reviews(ctx.conn, rows, ctx.run_id)
        ctx.conn.execute("UPDATE products SET reviews_collected_at = now() WHERE asin = ANY(%s)",
                         (batch,))
        done += len(batch)
        ctx.progress(done, total)
        ctx.log(f"  {len(rows)} critical reviews, {new_reviews} new so far")

    ctx.log(f"Done: {new_reviews} new reviews, {failed_batches} failed batches.")
    if failed_batches and failed_batches * batch_size >= total:
        raise RuntimeError("Every batch failed - check the Apify runs.")
