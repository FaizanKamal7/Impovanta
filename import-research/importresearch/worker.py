"""Local worker: runs the jobs the dashboard queued ("Run now").

Only used locally (docker compose). On Google Cloud the dashboard starts the
Cloud Run Job directly and no worker is needed.
"""

from __future__ import annotations

import subprocess
import sys
import time

from importresearch import db

POLL_SECONDS = 3


def main() -> None:
    conn = db.connect()
    db.init_schema(conn)
    print("worker: waiting for queued runs", flush=True)
    while True:
        row = conn.execute(
            "SELECT id, job_name FROM job_runs WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if not row:
            time.sleep(POLL_SECONDS)
            continue
        print(f"worker: starting run {row['id']} ({row['job_name']})", flush=True)
        # Each run in its own process, exactly as a Cloud Run Job would run it.
        result = subprocess.run([sys.executable, "-m", "importresearch.runner", row["job_name"],
                                 "--run-id", str(row["id"])])
        print(f"worker: run {row['id']} exited with {result.returncode}", flush=True)
        # If the runner could not even claim the run, don't loop on it forever.
        conn.execute(
            """UPDATE job_runs SET status = 'failed', finished_at = now(),
                      error = COALESCE(error, 'Runner exited before starting the job.')
               WHERE id = %s AND status = 'queued'""", (row["id"],))


if __name__ == "__main__":
    main()
