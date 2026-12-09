"""Job 3: group each product's critical reviews into complaint themes with Claude.

Output per theme: label, description, review count, share of the product's analysed
critical reviews, fixable yes/no and a fix idea. Each theme also stores which reviews
belong to it, so the dashboard can show reviews grouped by theme.
"""

from __future__ import annotations

import json

import anthropic

from importresearch.errors import BudgetExceeded

TITLE = "Analyse reviews"
DESCRIPTION = "Groups each product's critical reviews into complaint themes (Claude API)."
PAID = True

# Models that accept the server-side refusal fallback (re-runs a declined request on
# another model inside the same call).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                   "claude-fable-5-2", "claude-fable-5-1"}
CHARS_PER_TOKEN = 3.5
PROMPT_OVERHEAD_TOKENS = 700

SYSTEM = (
    "You analyse critical Amazon.de customer reviews for a small importer who wants to "
    "source an improved version of the product from a factory and sell it in Germany. "
    "You group complaints into clear, non-overlapping themes and judge honestly whether "
    "a better product specification would fix each one."
)

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "theme": {"type": "string"},
                    "description": {"type": "string"},
                    "review_ids": {"type": "array", "items": {"type": "integer"}},
                    "fixable": {"type": "boolean"},
                    "fix_idea": {"type": "string"},
                },
                "required": ["theme", "description", "review_ids", "fixable", "fix_idea"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["themes"],
    "additionalProperties": False,
}


def products_to_analyse(conn, cfg) -> list[dict]:
    a = cfg["analyse_reviews"]
    return conn.execute(
        """SELECT p.asin, p.title, p.category, count(r.id) AS n_reviews,
                  sum(length(coalesce(r.title, '')) + length(coalesce(r.text, ''))) AS n_chars
           FROM products p
           JOIN reviews r ON r.asin = p.asin AND (r.rating IS NULL OR r.rating <= 3)
           GROUP BY p.asin
           HAVING count(r.id) >= %s
              AND (p.themes_analysed_at IS NULL OR max(r.collected_at) > p.themes_analysed_at)
           ORDER BY p.asin""",
        (int(a["min_reviews"]),),
    ).fetchall()


def _prices(cfg) -> tuple[float, float]:
    a = cfg["analyse_reviews"]
    p = a["price_per_mtok"].get(a["model"])
    if not p:
        raise RuntimeError(f"No price for model {a['model']} in analyse_reviews.price_per_mtok")
    return float(p["input"]), float(p["output"])


def estimate_product_usd(row: dict, cfg: dict) -> float:
    a = cfg["analyse_reviews"]
    price_in, price_out = _prices(cfg)
    n = int(row["n_reviews"])
    share = min(1.0, int(a["max_reviews_per_product"]) / n) if n else 1.0
    tokens_in = PROMPT_OVERHEAD_TOKENS + (int(row["n_chars"] or 0) * share) / CHARS_PER_TOKEN + n * 12
    tokens_out = int(a["est_output_tokens_per_product"])
    return (tokens_in * price_in + tokens_out * price_out) / 1_000_000


def estimate(conn, cfg) -> dict:
    rows = products_to_analyse(conn, cfg)
    usd = sum(estimate_product_usd(r, cfg) for r in rows)
    return {"items": len(rows), "usd": round(usd, 2),
            "what": f"{len(rows)} products with {cfg['analyse_reviews']['model']}"}


def build_prompt(product: dict, reviews: list[dict], max_themes: int) -> str:
    lines = []
    for r in reviews:
        stars = f"{r['rating']} stars" if r["rating"] is not None else "rating unknown"
        title = (r["title"] or "").strip()
        text = (r["text"] or "").strip()
        lines.append(f"[id {r['id']}] ({stars}) {title} - {text}")
    return (
        f"Product: {product['title']}\n"
        f"Amazon category: {product['category'] or 'unknown'}\n\n"
        f"Critical reviews (1-3 stars). They may be in German, English or other languages:\n"
        + "\n".join(lines)
        + f"""

Group the complaints into at most {max_themes} themes, biggest first.
- A review can belong to several themes. Reviews without a concrete complaint belong to none.
- theme: short English label (max 6 words), e.g. "Zipper breaks quickly".
- description: one English sentence describing the problem.
- review_ids: the ids (numbers in [id ...]) of the reviews that mention it.
- fixable: true if an importer could fix it by ordering a better specification from the
  factory (material, stitching, build quality, size, design, missing features, packaging,
  instructions). false for delivery damage, seller service, price, fake/wrong item,
  misuse, or expectations no product change would meet.
- fix_idea: for fixable themes, one concrete spec change; otherwise an empty string."""
    )


def call_claude(client: anthropic.Anthropic, cfg: dict, prompt: str):
    a = cfg["analyse_reviews"]
    kwargs = dict(
        model=a["model"],
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
        output_config={
            "effort": a.get("effort", "low"),
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
    )
    if a["model"] in FALLBACK_MODELS:
        return client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    return client.messages.create(**kwargs)


def save_themes(conn, run_id: int, model: str, asin: str, review_ids: list[int],
                themes: list[dict]) -> int:
    valid = set(review_ids)
    n = len(review_ids)
    saved = 0
    with conn.transaction():
        conn.execute("DELETE FROM review_themes WHERE asin = %s", (asin,))
        for t in themes:
            ids = sorted(set(int(i) for i in t.get("review_ids", [])) & valid)
            if not ids:
                continue
            row = conn.execute(
                """INSERT INTO review_themes (asin, theme, description, review_count, share, fixable,
                                              fix_idea, reviews_analysed, model, run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (asin, t["theme"][:120], t.get("description", ""), len(ids), len(ids) / n,
                 bool(t["fixable"]), t.get("fix_idea", ""), n, model, run_id),
            ).fetchone()
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO review_theme_members (theme_id, review_id) VALUES (%s, %s)",
                    [(row["id"], rid) for rid in ids])
            saved += 1
        conn.execute(
            "UPDATE products SET themes_analysed_at = now(), themes_reviews_analysed = %s "
            "WHERE asin = %s", (n, asin))
    return saved


def run(ctx) -> None:
    cfg = ctx.cfg
    a = cfg["analyse_reviews"]
    rows = products_to_analyse(ctx.conn, cfg)
    if not rows:
        ctx.log("No products with new critical reviews - nothing to do.")
        return
    est = estimate(ctx.conn, cfg)
    ctx.require_budget(est["usd"], est["what"])

    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment
    price_in, price_out = _prices(cfg)
    total, failures = len(rows), 0
    ctx.progress(0, total)

    for i, product in enumerate(rows, start=1):
        # Stop before a call that could take us past the approved budget.
        next_cost = estimate_product_usd(product, cfg)
        if ctx.cost_usd + next_cost > ctx.budget_usd:
            raise BudgetExceeded(
                f"Stopped after {i - 1} of {total} products: the next call (~${next_cost:.3f}) "
                f"would pass the approved ${ctx.budget_usd:.2f} (spent ${ctx.cost_usd:.2f}).")

        reviews = ctx.conn.execute(
            """SELECT id, rating, title, text FROM reviews
               WHERE asin = %s AND (rating IS NULL OR rating <= 3)
               ORDER BY collected_at DESC, id DESC LIMIT %s""",
            (product["asin"], int(a["max_reviews_per_product"])),
        ).fetchall()
        prompt = build_prompt(product, reviews, int(a["max_themes"]))

        try:
            resp = call_claude(client, cfg, prompt)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError,
                anthropic.NotFoundError):
            raise  # configuration problem: stop the whole job
        except (anthropic.BadRequestError, anthropic.RateLimitError,
                anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            failures += 1
            ctx.log(f"{product['asin']}: API error, skipped ({type(e).__name__}: {e})")
            ctx.progress(i, total)
            continue

        usage = resp.usage
        ctx.add_cost((usage.input_tokens * price_in + usage.output_tokens * price_out) / 1_000_000)

        if resp.stop_reason == "refusal":
            failures += 1
            ctx.log(f"{product['asin']}: model declined ({getattr(resp, 'stop_details', None)}), skipped")
        elif resp.stop_reason == "max_tokens":
            failures += 1
            ctx.log(f"{product['asin']}: answer cut off at max_tokens, skipped")
        else:
            text = next((b.text for b in resp.content if b.type == "text"), "")
            try:
                themes = json.loads(text)["themes"]
            except (ValueError, KeyError) as e:
                failures += 1
                ctx.log(f"{product['asin']}: could not parse answer ({e}), skipped")
            else:
                n = save_themes(ctx.conn, ctx.run_id, resp.model, product["asin"],
                                [r["id"] for r in reviews], themes)
                fixable = sum(1 for t in themes if t.get("fixable"))
                ctx.log(f"{product['asin']}: {len(reviews)} reviews -> {n} themes "
                        f"({fixable} fixable), {usage.input_tokens}+{usage.output_tokens} tokens")
        ctx.progress(i, total)

    ctx.log(f"Done: {total - failures} analysed, {failures} skipped, ${ctx.cost_usd:.3f} spent.")
    if failures == total:
        raise RuntimeError("Every product failed - see the log above.")
