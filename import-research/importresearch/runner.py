"""Shared job runner.

    python -m importresearch.runner <job_name> [--run-id N] [--trigger cli|schedule]
                                              [--approve-budget USD]

- With --run-id it claims a run the dashboard queued (status 'queued' -> 'running').
- Without it, it creates a new job_runs row (weekly schedule or command line).
- The job reports progress, cost and log lines through JobContext; the runner
  writes them to job_runs every couple of seconds so the dashboard can show them live.

Spending approval: paid jobs call ctx.require_budget(estimate) before they spend
anything, and ctx.check_spend() while they run. The approved budget is
  - the amount approved in the dashboard's "Run now" dialog, or
  - approval.scheduled_budget_usd[job] for scheduled runs (default 0), or
  - --approve-budget for command-line runs (default 0).
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
import traceback
from collections import deque
from datetime import datetime, timezone

from importresearch import db
from importresearch.config import load_config
from importresearch.errors import BudgetExceeded, NeedsApproval
from importresearch.jobs import REGISTRY

LOG_LINES = 60
FLUSH_SECONDS = 2.0


class JobContext:
    def __init__(self, conn, run: dict, cfg: dict, budget_usd: float):
        self.conn = conn
        self.run_id = run["id"]
        self.job_name = run["job_name"]
        self.trigger = run["trigger"]
        self.cfg = cfg
        self.budget_usd = float(budget_usd or 0)
        self.cost_usd = 0.0
        self.items_done = 0
        self.items_total: int | None = None
        self._log: deque[str] = deque(maxlen=LOG_LINES)
        self._last_flush = 0.0

    # -- logging & progress ---------------------------------------------------
    def log(self, message: str) -> None:
        line = f"{datetime.now(timezone.utc):%H:%M:%S} {message}"
        print(line, flush=True)
        for part in line.splitlines() or [""]:
            self._log.append(part)
        self.flush()

    def progress(self, done: int, total: int | None = None) -> None:
        self.items_done = int(done)
        if total is not None:
            self.items_total = int(total)
        self.flush()

    def set_cost(self, usd: float) -> None:
        self.cost_usd = float(usd)
        self.flush()

    def add_cost(self, usd: float) -> None:
        self.set_cost(self.cost_usd + float(usd))

    def flush(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_flush < FLUSH_SECONDS:
            return
        self._last_flush = now
        self.conn.execute(
            """UPDATE job_runs SET items_done = %s, items_total = %s, estimated_cost_usd = %s,
                      log_tail = %s, heartbeat_at = now() WHERE id = %s""",
            (self.items_done, self.items_total, round(self.cost_usd, 4),
             "\n".join(self._log), self.run_id),
        )

    # -- spending guard -------------------------------------------------------
    def require_budget(self, estimate_usd: float, what: str) -> None:
        """Call before spending. Stops the job if the estimate is above the approved budget."""
        self.log(f"Estimated cost: ${estimate_usd:.2f} for {what}; approved budget ${self.budget_usd:.2f}")
        if estimate_usd > self.budget_usd + 1e-9:
            hint = {
                "schedule": "raise this job's weekly budget on the Settings page",
                "cli": "pass --approve-budget",
            }.get(self.trigger, "approve a higher budget in the Run now dialog")
            raise NeedsApproval(
                f"Needs approval: estimated ${estimate_usd:.2f} for {what} is above the approved "
                f"budget of ${self.budget_usd:.2f}. Nothing was spent. To run it, {hint}.")

    def remaining_budget(self) -> float:
        return self.budget_usd - self.cost_usd

    def check_spend(self) -> None:
        if self.cost_usd >= self.budget_usd - 1e-9 and self.budget_usd > 0:
            raise BudgetExceeded(
                f"Stopped: spent ${self.cost_usd:.2f} of the approved ${self.budget_usd:.2f}.")


def _budget_for(run: dict, cfg: dict) -> float:
    if run.get("approved_budget_usd") is not None:
        return float(run["approved_budget_usd"])
    if run["trigger"] == "schedule":
        return float(cfg.get("approval", {}).get("scheduled_budget_usd", {}).get(run["job_name"], 0) or 0)
    return 0.0


def _claim_or_create(conn, args) -> dict:
    if args.run_id:
        run = conn.execute(
            """UPDATE job_runs SET status = 'running', started_at = now(), heartbeat_at = now()
               WHERE id = %s AND job_name = %s AND status = 'queued' RETURNING *""",
            (args.run_id, args.job),
        ).fetchone()
        if not run:
            raise SystemExit(f"Run {args.run_id} for {args.job} is not queued (already started?)")
        return run

    active = db.active_run(conn, args.job)
    run = conn.execute(
        """INSERT INTO job_runs (job_name, status, trigger, approved_budget_usd, started_at, heartbeat_at)
           VALUES (%s, 'running', %s, %s, now(), now()) RETURNING *""",
        (args.job, args.trigger, args.approve_budget),
    ).fetchone()
    if active:
        conn.execute(
            """UPDATE job_runs SET status = 'failed', finished_at = now(), error = %s WHERE id = %s""",
            (f"Skipped: run {active['id']} of {args.job} is still {active['status']}.", run["id"]),
        )
        raise SystemExit(f"Run {active['id']} of {args.job} is still {active['status']}; not starting.")
    return run


def _on_sigterm(signum, frame):  # Cloud Run sends SIGTERM on timeout / cancel
    raise SystemExit("Stopped by SIGTERM (timeout or cancelled)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an import-research job")
    parser.add_argument("job", choices=sorted(REGISTRY))
    parser.add_argument("--run-id", type=int, help="claim a run queued by the dashboard")
    parser.add_argument("--trigger", default="cli", choices=["cli", "schedule", "manual"])
    parser.add_argument("--approve-budget", type=float, default=None,
                        help="max USD this run may spend (paid jobs)")
    args = parser.parse_args(argv)

    signal.signal(signal.SIGTERM, _on_sigterm)
    conn = db.connect()
    db.init_schema(conn)
    run = _claim_or_create(conn, args)
    cfg = load_config(conn)
    job = REGISTRY[args.job]
    ctx = JobContext(conn, run, cfg, _budget_for(run, cfg))
    ctx.log(f"Run {run['id']}: {args.job} started (trigger: {run['trigger']})")

    status, error = "succeeded", None
    try:
        job.run(ctx)
        ctx.log("Finished.")
    except (NeedsApproval, BudgetExceeded) as e:
        status, error = "failed", str(e)
        ctx.log(str(e))
    except BaseException as e:  # noqa: BLE001 - record every failure, including SIGTERM
        status, error = "failed", f"{type(e).__name__}: {e}"
        for line in traceback.format_exc().splitlines()[-15:]:
            ctx.log(line)
    finally:
        ctx.flush(force=True)
        conn.execute(
            """UPDATE job_runs SET status = %s, finished_at = now(), error = %s,
                      estimated_cost_usd = %s WHERE id = %s""",
            (status, (error or None) and error[:4000], round(ctx.cost_usd, 4), run["id"]),
        )
        conn.close()
    return 0 if status == "succeeded" else 1


if __name__ == "__main__":
    sys.exit(main())
