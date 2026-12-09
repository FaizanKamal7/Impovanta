"""Dashboard: jobs, run history, ranked products, settings. Single-user login."""

from __future__ import annotations

import math
import os
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from importresearch import db, launcher
from importresearch.config import load_config, load_file_config
from importresearch.hashpw import verify_password
from importresearch.jobs import ORDER, REGISTRY
from importresearch.scoring import FACTOR_LABELS, FACTORS, FILTER_LABELS

HERE = Path(__file__).parent
TZ = ZoneInfo(os.environ.get("DISPLAY_TZ", "Europe/Berlin"))
STATUSES = ("queued", "running", "succeeded", "failed")
TRIGGERS = ("manual", "schedule", "cli")
MAX_BUDGET_USD = 500.0  # sanity cap for a single approval
PUBLIC_PATHS = ("/login", "/static/", "/healthz")

templates = Jinja2Templates(directory=str(HERE / "templates"))


# ---------------------------------------------------------------- formatting helpers

def fmt_dt(value) -> str:
    if not value:
        return "—"
    return value.astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def fmt_duration(seconds) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def fmt_usd(value) -> str:
    return "—" if value is None else f"${float(value):.2f}"


templates.env.filters.update(dt=fmt_dt, usd=fmt_usd, duration=fmt_duration)
templates.env.globals.update(FACTORS=FACTORS, FACTOR_LABELS=FACTOR_LABELS,
                             FILTER_LABELS=FILTER_LABELS)


def serialize_run(run: dict | None) -> dict | None:
    """Run row -> display-ready dict (used by templates and the polling API)."""
    if not run:
        return None
    started, finished = run["started_at"], run["finished_at"]
    if started:
        end = finished or datetime.now(timezone.utc)
        duration = (end - started).total_seconds()
    else:
        duration = None
    done, total = run["items_done"] or 0, run["items_total"]
    if run["status"] == "succeeded":
        pct = 100
    elif total:
        pct = max(0, min(100, round(done / total * 100)))
    else:
        pct = 0
    progress = f"{done} / {total} ({pct}%)" if total else (f"{done} items" if done else "—")
    return {
        "id": run["id"],
        "job_name": run["job_name"],
        "status": run["status"],
        "active": run["status"] in ("queued", "running"),
        "trigger": run["trigger"],
        "created": fmt_dt(run["created_at"]),
        "started": fmt_dt(started),
        "finished": fmt_dt(finished),
        "duration": fmt_duration(duration),
        "items_done": done,
        "items_total": total,
        "pct": pct,
        "progress": progress,
        "cost": fmt_usd(run["estimated_cost_usd"]),
        "budget": fmt_usd(run["approved_budget_usd"]),
        "error": run["error"] or "",
        "log_tail": run["log_tail"] or "",
    }


def suggested_budget(estimate_usd: float) -> float:
    if estimate_usd <= 0:
        return 0.0
    return max(0.5, math.ceil(estimate_usd * 1.25 * 2) / 2)  # +25%, rounded up to 0.50


# ---------------------------------------------------------------- app plumbing

@asynccontextmanager
async def lifespan(app: FastAPI):
    with db.connect() as conn:
        db.init_schema(conn)
    yield


def flash(request: Request, text: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append({"text": text, "kind": kind})


def render(request: Request, name: str, active: str = "", **ctx):
    flashes = request.session.pop("flash", [])
    return templates.TemplateResponse(
        request, name, {"active": active, "flashes": flashes,
                        "user": request.session.get("user"), **ctx})


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def create_app() -> FastAPI:
    secret = os.environ.get("SESSION_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("SESSION_SECRET must be set to a random string of 32+ characters")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != "null" and urlparse(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("Cross-site request blocked", status_code=403)
        if not path.startswith(PUBLIC_PATHS) and not request.session.get("user"):
            if path.startswith("/api/"):
                return JSONResponse({"error": "login required"}, status_code=401)
            return redirect("/login?next=" + quote(path))
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-ancestors 'none'; form-action 'self'")
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # Added after the guard so it wraps it: the guard can read request.session.
    app.add_middleware(
        SessionMiddleware, secret_key=secret, session_cookie="ir_session",
        max_age=7 * 24 * 3600, same_site="strict",
        https_only=os.environ.get("COOKIE_SECURE", "false").lower() == "true")

    register_routes(app)
    return app


# ---------------------------------------------------------------- routes

def register_routes(app: FastAPI) -> None:  # noqa: C901 - one place for all pages

    @app.get("/healthz")
    def healthz():
        return PlainTextResponse("ok")

    # -- login ----------------------------------------------------------------
    @app.get("/login")
    def login_page(request: Request, next: str = "/jobs"):
        return render(request, "login.html", next=next)

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""),
              next: str = Form("/jobs")):
        expected_user = os.environ.get("DASHBOARD_USER", "admin")
        stored = os.environ.get("DASHBOARD_PASSWORD_HASH", "")
        if not stored:
            flash(request, "DASHBOARD_PASSWORD_HASH is not configured on the server.", "error")
            return redirect("/login")
        if username != expected_user or not verify_password(password, stored):
            time.sleep(1.0)  # slow down guessing
            flash(request, "Wrong username or password.", "error")
            return redirect("/login?next=" + quote(next))
        request.session.clear()
        request.session["user"] = username
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/jobs"
        return redirect(safe_next)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return redirect("/login")

    @app.get("/")
    def home():
        return redirect("/jobs")

    # -- jobs -----------------------------------------------------------------
    def job_cards(conn, cfg) -> list[dict]:
        cards = []
        for name in ORDER:
            mod = REGISTRY[name]
            last = conn.execute(
                "SELECT * FROM job_runs WHERE job_name = %s ORDER BY id DESC LIMIT 1", (name,)
            ).fetchone()
            try:
                est = mod.estimate(conn, cfg)
            except Exception as e:  # noqa: BLE001 - show, don't crash the page
                est = {"items": 0, "usd": 0.0, "what": f"estimate failed: {e}"}
            cards.append({
                "name": name, "title": mod.TITLE, "description": mod.DESCRIPTION,
                "paid": mod.PAID, "last": serialize_run(last), "estimate": est,
                "suggested": suggested_budget(float(est["usd"])),
                "scheduled_budget": cfg.get("approval", {}).get("scheduled_budget_usd", {}).get(name),
            })
        return cards

    @app.get("/jobs")
    def jobs_page(request: Request):
        with db.connect() as conn:
            db.reap_stale_runs(conn)
            cfg = load_config(conn)
            cards = job_cards(conn, cfg)
        return render(request, "jobs.html", active="/jobs", jobs=cards)

    @app.get("/api/jobs")
    def api_jobs():
        with db.connect() as conn:
            db.reap_stale_runs(conn)
            out = {}
            for name in ORDER:
                last = conn.execute(
                    "SELECT * FROM job_runs WHERE job_name = %s ORDER BY id DESC LIMIT 1", (name,)
                ).fetchone()
                out[name] = serialize_run(last)
        return JSONResponse(out)

    @app.post("/jobs/{name}/run")
    def run_now(request: Request, name: str, budget_usd: str = Form("0"),
                confirm: str = Form(""), back: str = Form("/jobs")):
        if name not in REGISTRY:
            raise HTTPException(404, "Unknown job")
        back = back if back.startswith("/") and not back.startswith("//") else "/jobs"
        if confirm != "yes":
            flash(request, "Not started: the run was not confirmed.", "error")
            return redirect(back)
        mod = REGISTRY[name]
        budget = None
        if mod.PAID:
            try:
                budget = round(float(budget_usd), 2)
            except ValueError:
                budget = -1
            if not 0 <= budget <= MAX_BUDGET_USD:
                flash(request, f"Budget must be between 0 and {MAX_BUDGET_USD:.0f} USD.", "error")
                return redirect(back)
        with db.connect() as conn:
            db.reap_stale_runs(conn)
            active = db.active_run(conn, name)
            if active:
                flash(request, f"{mod.TITLE} is already {active['status']} (run {active['id']}).", "error")
                return redirect(back)
            run = conn.execute(
                """INSERT INTO job_runs (job_name, status, trigger, approved_budget_usd)
                   VALUES (%s, 'queued', 'manual', %s) RETURNING id""", (name, budget),
            ).fetchone()
            try:
                how = launcher.launch(run["id"], name)
            except Exception as e:  # noqa: BLE001
                conn.execute("UPDATE job_runs SET status = 'failed', finished_at = now(), error = %s "
                             "WHERE id = %s", (f"Could not start: {e}", run["id"]))
                flash(request, f"Could not start {mod.TITLE}: {e}", "error")
                return redirect(back)
        approved = f" with up to ${budget:.2f} approved" if budget is not None else ""
        flash(request, f"{mod.TITLE}: run {run['id']} {how}{approved}.", "ok")
        return redirect(back)

    # -- run history ----------------------------------------------------------
    @app.get("/runs")
    def runs_page(request: Request, job: str = "", status: str = "", trigger: str = "",
                  date_from: str = "", date_to: str = ""):
        where, params = [], []
        if job in REGISTRY:
            where.append("job_name = %s"); params.append(job)
        if status in STATUSES:
            where.append("status = %s"); params.append(status)
        if trigger in TRIGGERS:
            where.append("trigger = %s"); params.append(trigger)
        for value, op in ((date_from, ">="), (date_to, "<")):
            try:
                d = date.fromisoformat(value)
            except ValueError:
                continue
            if op == "<":
                d += timedelta(days=1)
            where.append(f"created_at {op} %s")
            params.append(datetime(d.year, d.month, d.day, tzinfo=TZ))
        sql = "SELECT * FROM job_runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT 300"
        with db.connect() as conn:
            db.reap_stale_runs(conn)
            runs = [serialize_run(r) for r in conn.execute(sql, params).fetchall()]
        filters = dict(job=job, status=status, trigger=trigger, date_from=date_from, date_to=date_to)
        return render(request, "runs.html", active="/runs", runs=runs, filters=filters,
                      jobs=ORDER, statuses=STATUSES, triggers=TRIGGERS, titles={
                          n: REGISTRY[n].TITLE for n in ORDER})

    @app.get("/runs/{run_id}")
    def run_detail(request: Request, run_id: int):
        with db.connect() as conn:
            run = conn.execute("SELECT * FROM job_runs WHERE id = %s", (run_id,)).fetchone()
        if not run:
            raise HTTPException(404, "Run not found")
        return render(request, "run_detail.html", active="/runs", run=serialize_run(run),
                      title=REGISTRY.get(run["job_name"]).TITLE if run["job_name"] in REGISTRY
                      else run["job_name"])

    @app.get("/api/runs/{run_id}")
    def api_run(run_id: int):
        with db.connect() as conn:
            db.reap_stale_runs(conn)
            run = conn.execute("SELECT * FROM job_runs WHERE id = %s", (run_id,)).fetchone()
        if not run:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(serialize_run(run))

    # -- products -------------------------------------------------------------
    @app.get("/products")
    def products_page(request: Request, view: str = "ranked", keyword: str = "", q: str = ""):
        with db.connect() as conn:
            latest = conn.execute(
                "SELECT run_id, week, max(created_at) AS created_at FROM product_scores "
                "GROUP BY run_id, week ORDER BY run_id DESC LIMIT 1").fetchone()
            keywords = [r["keyword"] for r in conn.execute(
                "SELECT DISTINCT keyword FROM products WHERE keyword <> '' ORDER BY keyword")]
            total_products = conn.execute("SELECT count(*) AS n FROM products").fetchone()["n"]
            rows, counts = [], {}
            if latest:
                counts = conn.execute(
                    """SELECT count(*) FILTER (WHERE NOT excluded) AS ranked,
                              count(*) FILTER (WHERE shortlisted) AS shortlist,
                              count(*) FILTER (WHERE flagged) AS flagged,
                              count(*) FILTER (WHERE excluded) AS excluded,
                              count(*) AS "all"
                       FROM product_scores WHERE run_id = %s""", (latest["run_id"],)).fetchone()
                where, params = ["s.run_id = %s"], [latest["run_id"]]
                view_sql = {"shortlist": "s.shortlisted", "flagged": "s.flagged",
                            "excluded": "s.excluded", "ranked": "NOT s.excluded"}.get(view)
                if view_sql:
                    where.append(view_sql)
                if keyword:
                    where.append("p.keyword = %s"); params.append(keyword)
                if q:
                    where.append("(p.title ILIKE %s OR p.asin ILIKE %s OR p.brand ILIKE %s)")
                    params += [f"%{q}%"] * 3
                rows = conn.execute(
                    f"""SELECT s.*, p.title, p.brand, p.keyword, p.price_eur, p.url, p.ratings_count
                        FROM product_scores s JOIN products p ON p.asin = s.asin
                        WHERE {' AND '.join(where)}
                        ORDER BY s.excluded, s.rank NULLS LAST, s.total DESC LIMIT 500""",
                    params).fetchall()
        return render(request, "products.html", active="/products", rows=rows, latest=latest,
                      counts=counts, view=view, keyword=keyword, q=q, keywords=keywords,
                      total_products=total_products)

    @app.get("/products/{asin}")
    def product_detail(request: Request, asin: str):
        with db.connect() as conn:
            product = conn.execute("SELECT * FROM products WHERE asin = %s", (asin,)).fetchone()
            if not product:
                raise HTTPException(404, "Product not found")
            inputs = conn.execute("SELECT * FROM product_inputs WHERE asin = %s", (asin,)).fetchone() or {
                k: None for k in ("landed_cost_eur", "packed_weight_kg", "supplier_count",
                                  "anti_dumping_duty", "seasonality", "restricted", "notes")}
            score = conn.execute(
                "SELECT * FROM product_scores WHERE asin = %s ORDER BY run_id DESC LIMIT 1", (asin,)
            ).fetchone()
            themes = conn.execute(
                "SELECT * FROM review_themes WHERE asin = %s ORDER BY review_count DESC, id", (asin,)
            ).fetchall()
            reviews = conn.execute(
                "SELECT * FROM reviews WHERE asin = %s ORDER BY rating NULLS LAST, id", (asin,)
            ).fetchall()
            members = conn.execute(
                """SELECT m.theme_id, m.review_id FROM review_theme_members m
                   JOIN review_themes t ON t.id = m.theme_id WHERE t.asin = %s""", (asin,)
            ).fetchall()
            cfg = load_config(conn)
        by_id = {r["id"]: r for r in reviews}
        grouped = {t["id"]: [] for t in themes}
        themed_ids = set()
        for m in members:
            if m["review_id"] in by_id:
                grouped[m["theme_id"]].append(by_id[m["review_id"]])
                themed_ids.add(m["review_id"])
        unthemed = [r for r in reviews if r["id"] not in themed_ids]
        return render(request, "product_detail.html", active="/products", p=product,
                      inputs=inputs, score=score, themes=themes, grouped=grouped,
                      unthemed=unthemed, review_count=len(reviews),
                      thresholds=cfg["scoring"]["thresholds"])

    @app.post("/products/{asin}/inputs")
    async def save_inputs(request: Request, asin: str):
        form = await request.form()

        def num(key, cast=float, lo=0.0, hi=1e6):
            raw = str(form.get(key, "")).strip().replace(",", ".")
            if raw == "":
                return None
            value = cast(float(raw)) if cast is int else cast(raw)
            if not lo <= value <= hi:
                raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
            return value

        try:
            values = {
                "landed_cost_eur": num("landed_cost_eur", float, 0, 10_000),
                "packed_weight_kg": num("packed_weight_kg", float, 0, 1_000),
                "supplier_count": num("supplier_count", int, 0, 10_000),
                "seasonality": num("seasonality", float, 0, 1),
            }
        except ValueError as e:
            flash(request, f"Not saved: {e}", "error")
            return redirect(f"/products/{quote(asin)}#inputs")
        duty = {"yes": True, "no": False}.get(str(form.get("anti_dumping_duty", "")))
        restricted = str(form.get("restricted", "auto"))
        if restricted not in ("auto", "ok", "excluded"):
            restricted = "auto"
        notes = str(form.get("notes", ""))[:2000]
        with db.connect() as conn:
            if not conn.execute("SELECT 1 FROM products WHERE asin = %s", (asin,)).fetchone():
                raise HTTPException(404, "Product not found")
            conn.execute(
                """INSERT INTO product_inputs (asin, landed_cost_eur, packed_weight_kg, supplier_count,
                                               anti_dumping_duty, seasonality, restricted, notes, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                   ON CONFLICT (asin) DO UPDATE SET
                     landed_cost_eur = EXCLUDED.landed_cost_eur, packed_weight_kg = EXCLUDED.packed_weight_kg,
                     supplier_count = EXCLUDED.supplier_count, anti_dumping_duty = EXCLUDED.anti_dumping_duty,
                     seasonality = EXCLUDED.seasonality, restricted = EXCLUDED.restricted,
                     notes = EXCLUDED.notes, updated_at = now()""",
                (asin, values["landed_cost_eur"], values["packed_weight_kg"], values["supplier_count"],
                 duty, values["seasonality"], restricted, notes))
        flash(request, "Inputs saved. Run 'Score products' (free) to update the ranking.", "ok")
        return redirect(f"/products/{quote(asin)}#inputs")

    # -- settings -------------------------------------------------------------
    @app.get("/settings")
    def settings_page(request: Request):
        with db.connect() as conn:
            cfg = load_config(conn)
            has_overrides = bool(db.get_overrides(conn))
        paid_jobs = [n for n in ORDER if REGISTRY[n].PAID]
        return render(request, "settings.html", active="/settings", cfg=cfg,
                      has_overrides=has_overrides, paid_jobs=paid_jobs,
                      titles={n: REGISTRY[n].TITLE for n in ORDER},
                      models=list(cfg["analyse_reviews"]["price_per_mtok"]))

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        base = load_file_config()
        try:
            new = settings_from_form(form, base)
        except ValueError as e:
            flash(request, f"Not saved: {e}", "error")
            return redirect("/settings")
        overrides = diff_dict(new, base)
        with db.connect() as conn:
            db.save_overrides(conn, overrides)
        wsum = sum(new["scoring"]["weights"].values())
        if abs(wsum - 100) > 1e-6:
            flash(request, f"Saved. Note: weights add up to {wsum:g}, scores are normalised to 100.",
                  "info")
        else:
            flash(request, "Settings saved. Run 'Score products' to apply them to the ranking.", "ok")
        return redirect("/settings")

    @app.post("/settings/reset")
    def reset_settings(request: Request):
        with db.connect() as conn:
            db.clear_overrides(conn)
        flash(request, "Settings reset to config/settings.yaml.", "ok")
        return redirect("/settings")


def settings_from_form(form, base: dict) -> dict:
    """Build the editable part of the config from the Settings form (raises ValueError)."""
    def number(key, lo, hi, cast=float):
        raw = str(form.get(key, "")).strip().replace(",", ".")
        try:
            value = cast(float(raw)) if cast is int else cast(raw)
        except ValueError:
            raise ValueError(f"'{key}' must be a number") from None
        if not lo <= value <= hi:
            raise ValueError(f"'{key}' must be between {lo:g} and {hi:g}")
        return value

    keywords = []
    for line in str(form.get("keywords", "")).splitlines():
        kw = line.strip()
        if kw and kw not in keywords:
            if len(kw) > 80:
                raise ValueError(f"keyword too long: {kw[:30]}...")
            keywords.append(kw)
    if len(keywords) > 50:
        raise ValueError("at most 50 keywords")

    model = str(form.get("llm_model", ""))
    if model not in base["analyse_reviews"]["price_per_mtok"]:
        raise ValueError("unknown model")
    effort = str(form.get("llm_effort", "low"))
    if effort not in ("low", "medium", "high"):
        raise ValueError("unknown effort level")

    return {
        "keywords": keywords,
        "approval": {"scheduled_budget_usd": {
            name: number(f"budget_{name}", 0, MAX_BUDGET_USD)
            for name in ORDER if REGISTRY[name].PAID}},
        "collect_products": {"products_per_keyword": number("products_per_keyword", 1, 100, int)},
        "collect_reviews": {"max_reviews_per_product": number("max_reviews_per_product", 1, 100, int)},
        "analyse_reviews": {"model": model, "effort": effort},
        "scoring": {
            "weights": {f: number(f"weight_{f}", 0, 100) for f in FACTORS},
            "thresholds": {
                "landed_cost_multiple": number("th_landed_cost_multiple", 1, 20),
                "max_packed_weight_kg": number("th_max_packed_weight_kg", 0.1, 100),
                "min_suppliers": number("th_min_suppliers", 0, 100, int),
                "max_supplier_moq": number("th_max_supplier_moq", 1, 100_000, int),
                "dominant_brand_share": number("th_dominant_brand_share", 0.05, 1),
            },
            "shortlist_size": number("shortlist_size", 1, 100, int),
            "review_flag_score": number("review_flag_score", 0, 100),
            "unknown_factor_score": number("unknown_factor_score", 0, 1),
            "exclude_unknown_filters": form.get("exclude_unknown_filters") == "on",
        },
    }


def diff_dict(new: dict, base: dict) -> dict:
    """Only the values that differ from the file defaults are stored as overrides."""
    out = {}
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            sub = diff_dict(value, base[key])
            if sub:
                out[key] = sub
        elif base.get(key) != value:
            out[key] = value
    return out


app = create_app()
