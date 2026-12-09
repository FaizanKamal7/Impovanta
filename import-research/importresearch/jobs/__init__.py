"""Job registry. Each job module provides:

    TITLE, DESCRIPTION, PAID
    estimate(conn, cfg) -> {"items": int, "usd": float, "what": str}
    run(ctx)            -> None (raises on failure)
"""

from importresearch.jobs import analyse_reviews, collect_products, collect_reviews, score_products

REGISTRY = {
    "collect_products": collect_products,
    "collect_reviews": collect_reviews,
    "analyse_reviews": analyse_reviews,
    "score_products": score_products,
}

ORDER = list(REGISTRY)
