"""Apify helpers: start an actor, follow its run status for progress and cost."""

from __future__ import annotations

import os
import time
from typing import Callable

from apify_client import ApifyClient

from importresearch.errors import BudgetExceeded

TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
POLL_SECONDS = 10


def get_client() -> ApifyClient:
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        raise RuntimeError("APIFY_TOKEN is not set (environment variable / Secret Manager)")
    return ApifyClient(token)


def _get(obj, key, default=None):
    """Works with dict results (apify-client 1.x) and attribute objects."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def run_actor(ctx, client: ApifyClient, actor_id: str, run_input: dict, *,
              on_items: Callable[[int], None], max_items: int | None = None,
              price_per_item_usd: float = 0.0, timeout_minutes: int = 30) -> list[dict]:
    """Start an actor, poll it until it finishes, and return the dataset items.

    Cost shown on the dashboard = what this job had spent before + the larger of
    Apify's reported usage (usageTotalUsd) and items x price_per_item_usd, so
    pay-per-result actors are never under-counted. If the cost reaches the approved
    budget the Apify run is aborted.
    """
    run = client.actor(actor_id).start(
        run_input=run_input,
        max_items=max_items,
        timeout_secs=timeout_minutes * 60,
    )
    run_id, dataset_id = _get(run, "id"), _get(run, "defaultDatasetId")
    ctx.log(f"Apify run {run_id} started ({actor_id})")
    cost_before = ctx.cost_usd
    status = _get(run, "status")
    last_count = -1

    while True:
        info = client.run(run_id).get() or {}
        status = _get(info, "status", status)
        dataset = client.dataset(dataset_id).get() or {}
        count = int(_get(dataset, "itemCount", 0) or 0)
        usage = float(_get(info, "usageTotalUsd", 0) or 0)
        ctx.set_cost(cost_before + max(usage, count * price_per_item_usd))
        on_items(count)
        if count != last_count:
            ctx.log(f"Apify run {run_id}: {status}, {count} items, ${ctx.cost_usd - cost_before:.3f}")
            last_count = count
        if status in TERMINAL:
            break
        if ctx.budget_usd > 0 and ctx.cost_usd >= ctx.budget_usd:
            client.run(run_id).abort()
            ctx.log(f"Budget reached - aborted Apify run {run_id}")
            raise BudgetExceeded(
                f"Stopped: spent ${ctx.cost_usd:.2f} of the approved ${ctx.budget_usd:.2f}; "
                f"Apify run {run_id} aborted.")
        time.sleep(POLL_SECONDS)

    if status != "SUCCEEDED":
        raise RuntimeError(f"Apify run {run_id} ended with status {status} "
                           f"(see Apify Console > Runs)")
    items = []
    for it in client.dataset(dataset_id).iterate_items():
        items.append(it if isinstance(it, dict) else dict(it))
    return items
