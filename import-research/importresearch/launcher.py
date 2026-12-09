"""Starts a queued run.

LAUNCHER=local    -> nothing to do; the local worker container picks up queued runs.
LAUNCHER=cloudrun -> execute the Cloud Run Job "<JOB_PREFIX>-<job-name>" with
                     args overridden to: <job_name> --run-id <id>
"""

from __future__ import annotations

import os


def launch(run_id: int, job_name: str) -> str:
    mode = os.environ.get("LAUNCHER", "local")
    if mode == "local":
        return "queued for the local worker"
    if mode == "cloudrun":
        return _launch_cloud_run(run_id, job_name)
    raise RuntimeError(f"Unknown LAUNCHER={mode!r} (use local or cloudrun)")


def _launch_cloud_run(run_id: int, job_name: str) -> str:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    project = os.environ["GCP_PROJECT"]
    region = os.environ["GCP_REGION"]
    prefix = os.environ.get("JOB_PREFIX", "ir")
    cloud_job = f"{prefix}-{job_name.replace('_', '-')}"

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials)
    url = f"https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/{cloud_job}:run"
    body = {"overrides": {"containerOverrides": [{"args": [job_name, "--run-id", str(run_id)]}]}}
    resp = session.post(url, json=body, timeout=30)
    if resp.status_code >= 300:
        raise RuntimeError(f"Cloud Run job {cloud_job} could not be started: "
                           f"{resp.status_code} {resp.text[:300]}")
    return f"started Cloud Run job {cloud_job}"
