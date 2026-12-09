"""Scoring model: hard filters + weighted score out of 100.

Pure functions, no database access, so the logic is easy to test.
All weights and thresholds come from the `scoring` section of the config.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from statistics import median

FACTORS = (
    "demand",
    "margin",
    "quality_gap",
    "competition",
    "seasonality",
    "ease_of_import",
    "size_weight",
    "price_band",
)

FACTOR_LABELS = {
    "demand": "Demand",
    "margin": "Margin",
    "quality_gap": "Fixable quality gap",
    "competition": "Competition",
    "seasonality": "Seasonality",
    "ease_of_import": "Ease of import",
    "size_weight": "Size / weight",
    "price_band": "Price band",
}

FILTERS = (
    "restricted_category",
    "dominant_brand",
    "anti_dumping_duty",
    "landed_cost",
    "packed_weight",
    "suppliers",
)

FILTER_LABELS = {
    "restricted_category": "Restricted category",
    "dominant_brand": "No dominant brand",
    "anti_dumping_duty": "No EU anti-dumping duty",
    "landed_cost": "Landed cost x3 <= price",
    "packed_weight": "Packed weight",
    "suppliers": "Suppliers",
}

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"


@dataclass
class Product:
    asin: str
    title: str = ""
    brand: str = ""
    keyword: str = ""
    category: str = ""
    price_eur: float | None = None
    ratings_count: int | None = None
    stars_breakdown: dict | None = None
    # manual inputs (dashboard)
    landed_cost_eur: float | None = None
    packed_weight_kg: float | None = None
    supplier_count: int | None = None      # suppliers with MOQ <= max_supplier_moq
    anti_dumping_duty: bool | None = None
    seasonality: float | None = None       # 0..1, 1 = steady demand all year
    restricted: str = "auto"               # auto | ok | excluded
    # from analyse_reviews
    critical_reviews: int = 0              # critical reviews analysed
    fixable_reviews: int | None = None     # None = not analysed yet


@dataclass
class Niche:
    keyword: str
    product_count: int
    top_brand: str | None
    top_brand_share: float | None
    median_ratings: float | None


@dataclass
class FilterResult:
    name: str
    status: str  # pass | fail | unknown
    reason: str


@dataclass
class FactorResult:
    score: float
    reason: str
    known: bool = True


@dataclass
class ScoreResult:
    asin: str
    total: float
    excluded: bool
    filters: list[FilterResult]
    factors: dict[str, FactorResult]
    rank: int | None = None
    shortlisted: bool = False
    flagged: bool = False
    needs_data: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- helpers

def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def lin(x: float, zero_at: float, full_at: float) -> float:
    """Linear 0..1: 0 at `zero_at`, 1 at `full_at` (works in both directions)."""
    if full_at == zero_at:
        return 1.0 if x >= full_at else 0.0
    return clamp((x - zero_at) / (full_at - zero_at))


def log_scale(x: float, full_at: float) -> float:
    """0..1 on a log scale: 0 at x=0, 1 at x>=full_at."""
    if x <= 0:
        return 0.0
    return clamp(math.log10(x + 1) / math.log10(full_at + 1))


def critical_share(stars_breakdown: dict | None) -> float | None:
    """Share of 1-3 star ratings from Amazon's breakdown {'5star': 0.77, ...}."""
    if not stars_breakdown:
        return None
    try:
        return sum(float(stars_breakdown.get(k) or 0) for k in ("1star", "2star", "3star"))
    except (TypeError, ValueError):
        return None


def _brand_key(brand: str | None) -> str:
    return (brand or "").strip().lower()


def build_niches(products: list[Product]) -> dict[str, Niche]:
    """Per-keyword competition stats: brand concentration and median ratings."""
    groups: dict[str, list[Product]] = {}
    for p in products:
        groups.setdefault(p.keyword or "", []).append(p)

    niches = {}
    for kw, items in groups.items():
        brand_ratings: dict[str, int] = {}
        brand_names: dict[str, str] = {}
        for p in items:
            key = _brand_key(p.brand)
            if key and p.ratings_count:
                brand_ratings[key] = brand_ratings.get(key, 0) + int(p.ratings_count)
                brand_names.setdefault(key, p.brand.strip())
        total = sum(brand_ratings.values())
        if total:
            top = max(brand_ratings, key=brand_ratings.get)
            top_brand, share = brand_names[top], brand_ratings[top] / total
        else:
            top_brand, share = None, None
        ratings = [p.ratings_count for p in items if p.ratings_count is not None]
        niches[kw] = Niche(
            keyword=kw,
            product_count=len(items),
            top_brand=top_brand,
            top_brand_share=share,
            median_ratings=median(ratings) if ratings else None,
        )
    return niches


def find_restricted_term(text: str, restricted_terms: dict) -> tuple[str, str] | None:
    """Return (group, matched text) for the first restricted pattern found."""
    text = (text or "").lower()
    for group, patterns in (restricted_terms or {}).items():
        for pattern in patterns:
            m = re.search(pattern, text, flags=re.IGNORECASE)
            if m:
                return group, m.group(0)
    return None


# ---------------------------------------------------------------- hard filters

def hard_filters(p: Product, niche: Niche | None, cfg: dict) -> list[FilterResult]:
    t = cfg["thresholds"]
    out: list[FilterResult] = []

    # 1. restricted categories (electrical, cosmetics, food, food-contact, toys, PPE/medical)
    if p.restricted == "excluded":
        out.append(FilterResult("restricted_category", FAIL, "marked as restricted by you"))
    elif p.restricted == "ok":
        out.append(FilterResult("restricted_category", PASS, "cleared by you"))
    else:
        hit = find_restricted_term(f"{p.title} {p.category}", cfg.get("restricted_terms", {}))
        if hit:
            group, term = hit
            out.append(FilterResult("restricted_category", FAIL,
                                    f"'{term}' suggests {group.replace('_', ' ')}"))
        else:
            out.append(FilterResult("restricted_category", PASS,
                                    "no restricted terms in title/category"))

    # 2. dominant brand in the keyword
    limit = t["dominant_brand_share"]
    if niche is None or niche.top_brand_share is None:
        out.append(FilterResult("dominant_brand", UNKNOWN, "no brand data for this keyword"))
    elif niche.top_brand_share >= limit:
        out.append(FilterResult("dominant_brand", FAIL,
                                f"{niche.top_brand} holds {niche.top_brand_share:.0%} of ratings "
                                f"for '{niche.keyword}' (limit {limit:.0%})"))
    else:
        out.append(FilterResult("dominant_brand", PASS,
                                f"largest brand {niche.top_brand} has "
                                f"{niche.top_brand_share:.0%} of ratings"))

    # 3. EU anti-dumping duty (manual input)
    if p.anti_dumping_duty is None:
        out.append(FilterResult("anti_dumping_duty", UNKNOWN, "not checked yet (manual input)"))
    elif p.anti_dumping_duty:
        out.append(FilterResult("anti_dumping_duty", FAIL, "EU anti-dumping duty applies"))
    else:
        out.append(FilterResult("anti_dumping_duty", PASS, "no anti-dumping duty"))

    # 4. landed cost x multiple <= selling price
    mult = t["landed_cost_multiple"]
    if p.landed_cost_eur is None or p.price_eur is None:
        out.append(FilterResult("landed_cost", UNKNOWN,
                                "landed cost not entered yet" if p.price_eur is not None
                                else "no selling price"))
    elif p.landed_cost_eur * mult <= p.price_eur:
        out.append(FilterResult("landed_cost", PASS,
                                f"€{p.landed_cost_eur:.2f} x {mult:g} = "
                                f"€{p.landed_cost_eur * mult:.2f} <= €{p.price_eur:.2f}"))
    else:
        out.append(FilterResult("landed_cost", FAIL,
                                f"€{p.landed_cost_eur:.2f} x {mult:g} = "
                                f"€{p.landed_cost_eur * mult:.2f} > €{p.price_eur:.2f}"))

    # 5. packed weight
    max_kg = t["max_packed_weight_kg"]
    if p.packed_weight_kg is None:
        out.append(FilterResult("packed_weight", UNKNOWN, "packed weight not entered yet"))
    elif p.packed_weight_kg <= max_kg:
        out.append(FilterResult("packed_weight", PASS, f"{p.packed_weight_kg:g} kg <= {max_kg:g} kg"))
    else:
        out.append(FilterResult("packed_weight", FAIL, f"{p.packed_weight_kg:g} kg > {max_kg:g} kg"))

    # 6. suppliers with low MOQ
    need, moq = t["min_suppliers"], t["max_supplier_moq"]
    if p.supplier_count is None:
        out.append(FilterResult("suppliers", UNKNOWN, "supplier count not entered yet"))
    elif p.supplier_count >= need:
        out.append(FilterResult("suppliers", PASS,
                                f"{p.supplier_count} suppliers with MOQ <= {moq}"))
    else:
        out.append(FilterResult("suppliers", FAIL,
                                f"only {p.supplier_count} suppliers with MOQ <= {moq} (need {need})"))
    return out


# ---------------------------------------------------------------- factors

def factor_scores(p: Product, niche: Niche | None, cfg: dict) -> dict[str, FactorResult]:
    f = cfg["factors"]
    t = cfg["thresholds"]
    unknown = float(cfg.get("unknown_factor_score", 0.5))

    def missing(reason: str) -> FactorResult:
        return FactorResult(unknown, f"no data: {reason}", known=False)

    out: dict[str, FactorResult] = {}

    # demand: product's ratings count as a sales proxy (log scale)
    if p.ratings_count is None:
        out["demand"] = missing("no ratings count")
    else:
        s = log_scale(p.ratings_count, f["demand"]["ratings_for_full_score"])
        out["demand"] = FactorResult(s, f"{p.ratings_count:,} ratings on amazon.de (sales proxy)")

    # margin: selling price / landed cost
    if p.price_eur and p.landed_cost_eur:
        m = p.price_eur / p.landed_cost_eur
        s = lin(m, f["margin"]["zero_at_multiple"], f["margin"]["full_at_multiple"])
        out["margin"] = FactorResult(s, f"price €{p.price_eur:.2f} / landed €{p.landed_cost_eur:.2f} "
                                        f"= {m:.1f}x")
    else:
        out["margin"] = missing("enter landed cost")

    # fixable quality gap: many critical ratings AND those complaints are fixable
    crit = critical_share(p.stars_breakdown)
    if p.fixable_reviews is None or p.critical_reviews <= 0:
        out["quality_gap"] = missing("reviews not analysed yet")
    else:
        fix_share = clamp(p.fixable_reviews / p.critical_reviews)
        if crit is None:
            crit_part, crit_txt = 0.5, "critical-rating share unknown"
        else:
            crit_part = lin(crit, 0.0, f["quality_gap"]["critical_share_for_full"])
            crit_txt = f"{crit:.0%} of ratings are 1-3 stars"
        out["quality_gap"] = FactorResult(
            crit_part * fix_share,
            f"{crit_txt}; {fix_share:.0%} of {p.critical_reviews} critical reviews name fixable issues")

    # competition: median ratings in the keyword (more = harder), log scale
    if niche is None or niche.median_ratings is None:
        out["competition"] = missing("no keyword data")
    else:
        s = 1.0 - log_scale(niche.median_ratings, f["competition"]["median_ratings_for_zero"])
        out["competition"] = FactorResult(
            s, f"median {niche.median_ratings:,.0f} ratings across {niche.product_count} "
               f"results for '{niche.keyword}'")

    # seasonality: manual 0..1
    if p.seasonality is None:
        out["seasonality"] = missing("manual input")
    else:
        s = clamp(float(p.seasonality))
        label = ("steady all year" if s >= 0.9 else "mildly seasonal" if s >= 0.5
                 else "strongly seasonal")
        out["seasonality"] = FactorResult(s, f"{label} (your input {s:g})")

    # ease of import: duty + supplier depth
    parts, reasons = [], []
    if p.anti_dumping_duty is not None:
        parts.append(0.0 if p.anti_dumping_duty else 1.0)
        reasons.append("anti-dumping duty" if p.anti_dumping_duty else "no anti-dumping duty")
    if p.supplier_count is not None:
        parts.append(lin(p.supplier_count, 0, f["ease_of_import"]["suppliers_for_full"]))
        reasons.append(f"{p.supplier_count} suppliers with MOQ <= {t['max_supplier_moq']}")
    if parts:
        out["ease_of_import"] = FactorResult(sum(parts) / len(parts), "; ".join(reasons))
    else:
        out["ease_of_import"] = missing("enter duty check and supplier count")

    # size / weight
    if p.packed_weight_kg is None:
        out["size_weight"] = missing("enter packed weight")
    else:
        sw = f["size_weight"]
        s = lin(p.packed_weight_kg, sw["zero_at_kg"], sw["full_at_kg"])
        out["size_weight"] = FactorResult(s, f"{p.packed_weight_kg:g} kg packed")

    # price band
    if p.price_eur is None:
        out["price_band"] = missing("no selling price")
    else:
        pb = f["price_band"]
        price = p.price_eur
        if pb["min_eur"] <= price <= pb["max_eur"]:
            s = 1.0
        elif price < pb["min_eur"]:
            s = lin(price, pb["zero_below_eur"], pb["min_eur"])
        else:
            s = lin(price, pb["zero_above_eur"], pb["max_eur"])
        out["price_band"] = FactorResult(
            s, f"€{price:.2f} (target band €{pb['min_eur']}-{pb['max_eur']})")
    return out


def weighted_total(factors: dict[str, FactorResult], weights: dict) -> float:
    wsum = sum(float(weights.get(k, 0)) for k in FACTORS)
    if wsum <= 0:
        return 0.0
    total = sum(float(weights.get(k, 0)) * factors[k].score for k in FACTORS)
    return round(total / wsum * 100, 1)


def score_product(p: Product, niche: Niche | None, cfg: dict) -> ScoreResult:
    filters = hard_filters(p, niche, cfg)
    factors = factor_scores(p, niche, cfg)
    failed = any(fr.status == FAIL for fr in filters)
    unknown = [fr.name for fr in filters if fr.status == UNKNOWN]
    excluded = failed or (bool(cfg.get("exclude_unknown_filters")) and bool(unknown))
    needs = unknown + [k for k, fr in factors.items() if not fr.known and k not in unknown]
    return ScoreResult(
        asin=p.asin,
        total=weighted_total(factors, cfg["weights"]),
        excluded=excluded,
        filters=filters,
        factors=factors,
        needs_data=needs,
    )


def score_all(products: list[Product], cfg: dict) -> list[ScoreResult]:
    """Score, rank and mark the shortlist / manual-review flag."""
    niches = build_niches(products)
    results = [score_product(p, niches.get(p.keyword or ""), cfg) for p in products]

    ranked = sorted((r for r in results if not r.excluded), key=lambda r: (-r.total, r.asin))
    size = int(cfg.get("shortlist_size", 10))
    flag_at = float(cfg.get("review_flag_score", 70))
    for i, r in enumerate(ranked, start=1):
        r.rank = i
        r.shortlisted = i <= size
        r.flagged = r.total >= flag_at

    excluded = sorted((r for r in results if r.excluded), key=lambda r: (-r.total, r.asin))
    return ranked + excluded
