"""Job 1: keywords -> Amazon.de products (refactor of amazon_research.py, step 1)."""

from __future__ import annotations

from urllib.parse import quote_plus

from importresearch import apify_util, db

TITLE = "Collect products"
DESCRIPTION = "Searches amazon.de for each keyword (Apify junglee/amazon-crawler)."
PAID = True


def estimate(conn, cfg) -> dict:
    c = cfg["collect_products"]
    n = len(cfg["keywords"]) * int(c["products_per_keyword"])
    usd = n * float(c["est_cost_per_1000_results_usd"]) / 1000 + float(c["est_cost_per_run_usd"])
    return {"items": n, "usd": round(usd, 2),
            "what": f"{len(cfg['keywords'])} keywords x {c['products_per_keyword']} products"}


def price_value(p):
    return p.get("value") if isinstance(p, dict) else p


def to_number(value, cast=float):
    try:
        return cast(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_items(items: list[dict], url_to_kw: dict[str, str]) -> list[dict]:
    products, seen = [], set()
    for it in items:
        asin = it.get("asin")
        if not asin or asin in seen:
            continue
        seen.add(asin)
        start = it.get("input") or it.get("searchUrl") or it.get("startUrl") or ""
        category = it.get("breadCrumbs") or ""
        if isinstance(category, list):
            category = " > ".join(str(c) for c in category)
        breakdown = it.get("starsBreakdown")
        products.append({
            "keyword": url_to_kw.get(start, ""),
            "asin": asin,
            "title": (it.get("title") or "")[:300],
            "brand": it.get("brand") or "",
            "price_eur": to_number(price_value(it.get("price"))),
            "stars": to_number(it.get("stars")),
            "ratings_count": to_number(it.get("reviewsCount"), int),
            "stars_breakdown": breakdown if isinstance(breakdown, dict) else None,
            "category": category,
            "url": it.get("url") or f"https://www.amazon.de/dp/{asin}",
        })
    return products


def run(ctx) -> None:
    cfg = ctx.cfg
    c = cfg["collect_products"]
    keywords = cfg["keywords"]
    if not keywords:
        ctx.log("No keywords configured - nothing to do.")
        return
    est = estimate(ctx.conn, cfg)
    ctx.require_budget(est["usd"], est["what"])

    total = est["items"]
    ctx.progress(0, total)
    start_urls = [{"url": f"https://www.amazon.de/s?k={quote_plus(k)}"} for k in keywords]
    url_to_kw = {u["url"]: k for u, k in zip(start_urls, keywords)}

    items = apify_util.run_actor(
        ctx, apify_util.get_client(), c["actor"],
        {
            "categoryOrProductUrls": start_urls,
            "maxItemsPerStartUrl": int(c["products_per_keyword"]),
            "language": "de",
        },
        on_items=lambda n: ctx.progress(min(n, total), total),
        max_items=total,
        price_per_item_usd=float(c["est_cost_per_1000_results_usd"]) / 1000,
        timeout_minutes=int(c["timeout_minutes"]),
    )
    products = parse_items(items, url_to_kw)
    saved = db.upsert_products(ctx.conn, products, ctx.run_id)
    missing_kw = sum(1 for p in products if not p["keyword"])
    ctx.progress(total, total)
    ctx.log(f"Saved {saved} products ({len(items)} items from Apify, "
            f"{missing_kw} without a keyword match).")
