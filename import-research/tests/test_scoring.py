import copy

import pytest

from importresearch.config import load_file_config
from importresearch.scoring import (
    FACTORS,
    FAIL,
    PASS,
    UNKNOWN,
    FactorResult,
    Product,
    build_niches,
    critical_share,
    factor_scores,
    find_restricted_term,
    hard_filters,
    lin,
    score_all,
    score_product,
    weighted_total,
)


@pytest.fixture
def cfg():
    return copy.deepcopy(load_file_config()["scoring"])


def good_product(**kw):
    """A product that passes every hard filter and has all data filled in."""
    base = dict(
        asin="B000GOOD01",
        title="Werkzeugtasche aus Canvas mit 20 Fächern",
        brand="NoName",
        keyword="Werkzeugtasche",
        category="Baumarkt > Werkzeugaufbewahrung",
        price_eur=39.0,
        ratings_count=5000,
        stars_breakdown={"5star": 0.6, "4star": 0.15, "3star": 0.1, "2star": 0.07, "1star": 0.08},
        landed_cost_eur=8.0,
        packed_weight_kg=0.8,
        supplier_count=6,
        anti_dumping_duty=False,
        seasonality=1.0,
        critical_reviews=20,
        fixable_reviews=20,
    )
    base.update(kw)
    return Product(**base)


def filters_by_name(results):
    return {r.name: r for r in results}


# ---------------------------------------------------------------- config

def test_config_weights_add_up_to_100(cfg):
    assert sum(cfg["weights"].values()) == 100
    assert set(cfg["weights"]) == set(FACTORS)


def test_config_matches_brief(cfg):
    w = cfg["weights"]
    assert (w["demand"], w["margin"], w["quality_gap"], w["competition"]) == (20, 20, 15, 15)
    assert (w["seasonality"], w["ease_of_import"], w["size_weight"], w["price_band"]) == (10, 10, 5, 5)
    t = cfg["thresholds"]
    assert t["landed_cost_multiple"] == 3
    assert t["max_packed_weight_kg"] == 3
    assert t["min_suppliers"] == 3 and t["max_supplier_moq"] == 300
    assert cfg["shortlist_size"] == 10 and cfg["review_flag_score"] == 70


# ---------------------------------------------------------------- helpers

def test_lin_both_directions():
    assert lin(5, 0, 10) == 0.5
    assert lin(-1, 0, 10) == 0.0
    assert lin(11, 0, 10) == 1.0
    assert lin(2, 3, 1) == 0.5      # falling: 1 at 1 kg, 0 at 3 kg


def test_critical_share():
    assert critical_share({"5star": 0.77, "4star": 0.14, "3star": 0.05, "2star": 0.02, "1star": 0.02}) \
        == pytest.approx(0.09)
    assert critical_share(None) is None


# ---------------------------------------------------------------- hard filters

def test_good_product_passes_all_filters(cfg):
    p = good_product()
    results = hard_filters(p, build_niches([p])["Werkzeugtasche"], cfg)
    # single product in its keyword -> its brand is 100% of the keyword = dominant
    assert filters_by_name(results)["dominant_brand"].status == FAIL
    others = [r for r in results if r.name != "dominant_brand"]
    assert all(r.status == PASS for r in others), others


@pytest.mark.parametrize("title, group", [
    ("Fahrradlicht LED mit Akku", "electrical_or_batteries"),
    ("Hundeleine mit USB Ladekabel", "electrical_or_batteries"),
    ("Gesichtscreme Bio 50ml", "cosmetics"),
    ("Hundefutter Trockenfutter 10kg", "food"),
    ("Brotdose Edelstahl für die Arbeit", "food_contact"),
    ("Spielzeug Werkzeugset", "toys_or_children"),
    ("Arbeitshandschuhe Leder", "ppe_or_medical"),
])
def test_restricted_terms_are_detected(cfg, title, group):
    hit = find_restricted_term(title, cfg["restricted_terms"])
    assert hit is not None and hit[0] == group


@pytest.mark.parametrize("title", [
    "Kulturbeutel Herren Leder zum Aufhängen",           # 'leder' must not match 'led'
    "Kulturbeutel Kosmetiktasche groß wasserdicht",      # cosmetics BAG is fine
    "Werkzeuggürtel mit Hammerhalter",
    "Hunde Autositzbezug für Hund und Kinder",           # not a children's item
    "Elektriker Werkzeugtasche mit 30 Fächern",          # electrician's bag, no electrics
    "Kulturbeutel mit Innenfutter",                      # lining, not food
    "Kabel Organizer Tasche",
    "Aufbewahrungskorb cremefarben",
])
def test_restricted_terms_no_false_positive(cfg, title):
    assert find_restricted_term(title, cfg["restricted_terms"]) is None


def test_manual_restricted_override(cfg):
    p = good_product(title="Hundeleine mit LED")
    assert filters_by_name(hard_filters(p, None, cfg))["restricted_category"].status == FAIL
    p.restricted = "ok"
    assert filters_by_name(hard_filters(p, None, cfg))["restricted_category"].status == PASS
    p2 = good_product(restricted="excluded")
    assert filters_by_name(hard_filters(p2, None, cfg))["restricted_category"].status == FAIL


def test_landed_cost_rule(cfg):
    ok = filters_by_name(hard_filters(good_product(price_eur=30.0, landed_cost_eur=10.0), None, cfg))
    assert ok["landed_cost"].status == PASS          # 10 x 3 = 30 <= 30 (boundary passes)
    bad = filters_by_name(hard_filters(good_product(price_eur=29.99, landed_cost_eur=10.0), None, cfg))
    assert bad["landed_cost"].status == FAIL
    unk = filters_by_name(hard_filters(good_product(landed_cost_eur=None), None, cfg))
    assert unk["landed_cost"].status == UNKNOWN


def test_weight_supplier_duty_rules(cfg):
    r = filters_by_name(hard_filters(good_product(packed_weight_kg=3.0, supplier_count=3,
                                                  anti_dumping_duty=False), None, cfg))
    assert (r["packed_weight"].status, r["suppliers"].status, r["anti_dumping_duty"].status) \
        == (PASS, PASS, PASS)
    r = filters_by_name(hard_filters(good_product(packed_weight_kg=3.1, supplier_count=2,
                                                  anti_dumping_duty=True), None, cfg))
    assert (r["packed_weight"].status, r["suppliers"].status, r["anti_dumping_duty"].status) \
        == (FAIL, FAIL, FAIL)


def test_dominant_brand(cfg):
    products = [
        good_product(asin="A1", brand="BigCo", ratings_count=9000),
        good_product(asin="A2", brand="bigco ", ratings_count=2000),   # same brand, other spelling
        good_product(asin="A3", brand="Other", ratings_count=1000),
    ]
    niche = build_niches(products)["Werkzeugtasche"]
    assert niche.top_brand == "BigCo"
    assert niche.top_brand_share == pytest.approx(11000 / 12000)
    assert filters_by_name(hard_filters(products[2], niche, cfg))["dominant_brand"].status == FAIL

    spread = [good_product(asin=f"S{i}", brand=f"B{i}", ratings_count=1000) for i in range(4)]
    niche = build_niches(spread)["Werkzeugtasche"]
    assert filters_by_name(hard_filters(spread[0], niche, cfg))["dominant_brand"].status == PASS


# ---------------------------------------------------------------- factors

def test_price_band(cfg):
    def pb(price):
        return factor_scores(good_product(price_eur=price), None, cfg)["price_band"].score
    assert pb(20) == 1.0 and pb(60) == 1.0 and pb(40) == 1.0
    assert pb(15) == pytest.approx(0.5)     # halfway between 10 and 20
    assert pb(75) == pytest.approx(0.5)     # halfway between 60 and 90
    assert pb(9) == 0.0 and pb(95) == 0.0


def test_size_weight(cfg):
    def sw(kg):
        return factor_scores(good_product(packed_weight_kg=kg), None, cfg)["size_weight"].score
    assert sw(0.5) == 1.0 and sw(1.0) == 1.0
    assert sw(2.0) == pytest.approx(0.5)
    assert sw(3.0) == 0.0


def test_margin(cfg):
    def m(price, landed):
        return factor_scores(good_product(price_eur=price, landed_cost_eur=landed), None, cfg)["margin"].score
    assert m(50, 10) == 1.0                 # 5x
    assert m(35, 10) == pytest.approx(0.5)  # 3.5x, halfway between 2x and 5x
    assert m(20, 10) == 0.0                 # 2x


def test_quality_gap(cfg):
    # 25% critical ratings (= full) and all critical reviews fixable -> 1.0
    p = good_product(critical_reviews=10, fixable_reviews=10,
                     stars_breakdown={"5star": 0.75, "3star": 0.1, "2star": 0.05, "1star": 0.1})
    assert factor_scores(p, None, cfg)["quality_gap"].score == pytest.approx(1.0)
    p.fixable_reviews = 5
    assert factor_scores(p, None, cfg)["quality_gap"].score == pytest.approx(0.5)
    p.fixable_reviews = None
    res = factor_scores(p, None, cfg)["quality_gap"]
    assert not res.known and res.score == cfg["unknown_factor_score"]


def test_missing_data_gives_neutral_score_with_reason(cfg):
    p = good_product(landed_cost_eur=None, packed_weight_kg=None, supplier_count=None,
                     anti_dumping_duty=None, seasonality=None)
    f = factor_scores(p, None, cfg)
    for name in ("margin", "seasonality", "ease_of_import", "size_weight"):
        assert not f[name].known
        assert f[name].score == 0.5
        assert f[name].reason.startswith("no data")


def test_every_factor_has_score_in_range_and_reason(cfg):
    products = [good_product(asin=f"P{i}", brand=f"B{i}", price_eur=10 + i * 10) for i in range(8)]
    for r in score_all(products, cfg):
        assert set(r.factors) == set(FACTORS)
        for fr in r.factors.values():
            assert 0.0 <= fr.score <= 1.0
            assert fr.reason


# ---------------------------------------------------------------- total, ranking

def test_weighted_total(cfg):
    ones = {k: FactorResult(1.0, "x") for k in FACTORS}
    assert weighted_total(ones, cfg["weights"]) == 100.0
    zeros = {k: FactorResult(0.0, "x") for k in FACTORS}
    assert weighted_total(zeros, cfg["weights"]) == 0.0
    only_demand = {k: FactorResult(1.0 if k == "demand" else 0.0, "x") for k in FACTORS}
    assert weighted_total(only_demand, cfg["weights"]) == 20.0


def test_weights_are_normalised_when_not_100(cfg):
    doubled = {k: v * 2 for k, v in cfg["weights"].items()}
    only_margin = {k: FactorResult(1.0 if k == "margin" else 0.0, "x") for k in FACTORS}
    assert weighted_total(only_margin, doubled) == 20.0


def test_failed_filter_excludes(cfg):
    p = good_product(packed_weight_kg=5.0)
    r = score_product(p, None, cfg)
    assert r.excluded


def test_unknown_filter_does_not_exclude_by_default(cfg):
    p = good_product(landed_cost_eur=None)
    r = score_product(p, None, cfg)
    assert not r.excluded
    assert "landed_cost" in r.needs_data
    cfg["exclude_unknown_filters"] = True
    assert score_product(p, None, cfg).excluded


def test_shortlist_is_top_10_and_flag_at_70(cfg):
    # 14 good products from different brands in one keyword (no dominant brand),
    # with falling demand so totals differ; plus 2 excluded products.
    products = [good_product(asin=f"G{i:02d}", brand=f"Brand{i}", ratings_count=6000 - i * 400)
                for i in range(14)]
    products += [
        good_product(asin="X1", brand="BrandX1", title="Taschenlampe LED mit Akku"),
        good_product(asin="X2", brand="BrandX2", packed_weight_kg=4.0),
    ]
    results = score_all(products, cfg)

    ranked = [r for r in results if not r.excluded]
    excluded = [r for r in results if r.excluded]
    assert {r.asin for r in excluded} == {"X1", "X2"}
    assert all(r.rank is None and not r.shortlisted and not r.flagged for r in excluded)

    assert [r.rank for r in ranked] == list(range(1, 15))
    assert [r.total for r in ranked] == sorted((r.total for r in ranked), reverse=True)
    assert sum(r.shortlisted for r in ranked) == 10
    assert all(r.shortlisted for r in ranked[:10]) and not any(r.shortlisted for r in ranked[10:])
    assert all(r.flagged == (r.total >= 70) for r in ranked)
    assert ranked[0].flagged  # the best product has everything filled in and scores high


def test_shortlist_always_10_even_when_scores_are_low(cfg):
    products = [good_product(asin=f"L{i:02d}", brand=f"B{i}", landed_cost_eur=None,
                             packed_weight_kg=None, supplier_count=None, anti_dumping_duty=None,
                             seasonality=None, fixable_reviews=None, ratings_count=50)
                for i in range(12)]
    results = score_all(products, cfg)
    assert sum(r.shortlisted for r in results) == 10
    assert not any(r.flagged for r in results)
