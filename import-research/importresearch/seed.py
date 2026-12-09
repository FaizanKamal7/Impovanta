"""Load the existing products.csv / reviews.csv into the database (idempotent).

    python -m importresearch.seed [--products PATH] [--reviews PATH]

Defaults: $SEED_DIR/products.csv and $SEED_DIR/reviews.csv (SEED_DIR defaults to data/seed).
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
from pathlib import Path

from importresearch import db


def parse_breakdown(value: str):
    if not value:
        return None
    for parser in (json.loads, ast.literal_eval):  # the CSV holds Python dict syntax
        try:
            result = parser(value)
            return result if isinstance(result, dict) else None
        except (ValueError, SyntaxError):
            continue
    return None


def num(value, cast=float):
    try:
        return cast(float(value)) if cast is int else cast(value)
    except (TypeError, ValueError):
        return None


def parse_bool(value):
    v = str(value).strip().lower()
    return True if v == "true" else False if v == "false" else None


def load_products(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{
            "keyword": row.get("keyword", ""),
            "asin": row["asin"],
            "title": row.get("title", ""),
            "brand": row.get("brand", ""),
            "price_eur": num(row.get("price_eur")),
            "stars": num(row.get("stars")),
            "ratings_count": num(row.get("ratings_count"), int),
            "stars_breakdown": parse_breakdown(row.get("stars_breakdown", "")),
            "category": row.get("category", ""),
            "url": row.get("url", ""),
        } for row in csv.DictReader(f) if row.get("asin")]


def load_reviews(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{
            "asin": row["asin"],
            "rating": num(row.get("rating"), int),
            "title": row.get("title", ""),
            "text": row.get("text", ""),
            "date": row.get("date", ""),
            "verified": parse_bool(row.get("verified")),
            "helpful": row.get("helpful") or row.get("helpful_count") or "",
            "variant": row.get("variant", ""),
        } for row in csv.DictReader(f) if row.get("asin")]


def main(argv=None) -> None:
    seed_dir = Path(os.environ.get("SEED_DIR", "data/seed"))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--products", type=Path, default=seed_dir / "products.csv")
    parser.add_argument("--reviews", type=Path, default=seed_dir / "reviews.csv")
    args = parser.parse_args(argv)

    conn = db.connect()
    db.init_schema(conn)

    if args.products.exists():
        products = load_products(args.products)
        print(f"products: {db.upsert_products(conn, products)} upserted from {args.products}")
    else:
        print(f"products: {args.products} not found, skipped")

    if args.reviews.exists():
        reviews = load_reviews(args.reviews)
        known = {r["asin"] for r in conn.execute("SELECT asin FROM products").fetchall()}
        reviews = [r for r in reviews if r["asin"] in known]
        new = db.insert_reviews(conn, reviews)
        asins = sorted({r["asin"] for r in reviews})
        conn.execute(
            "UPDATE products SET reviews_collected_at = COALESCE(reviews_collected_at, now()) "
            "WHERE asin = ANY(%s)", (asins,))
        print(f"reviews: {new} new of {len(reviews)} for {len(asins)} products from {args.reviews}")
    else:
        print(f"reviews: {args.reviews} not found, skipped")
    conn.close()


if __name__ == "__main__":
    main()
