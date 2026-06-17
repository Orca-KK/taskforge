import os
import re
import sys
import time
import threading
import subprocess
from datetime import datetime, timezone

import requests

from app.core.database import SessionLocal
from app.models.automation_job import AutomationJob
from app.models.job_run_log import JobRunLog


# How often the background loop wakes up to check for due jobs.
TICK_SECONDS = 30


def _utcnow():
    """Naive UTC timestamp.

    SQLite (with the default config) stores DateTime columns as naive, so we
    keep everything naive-UTC to avoid aware/naive comparison errors.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_schedule(schedule: str):
    """Convert a schedule string into an interval in seconds.

    Supports formats like "every_5_minutes", "every_30_seconds",
    "every_2_hours", and the singular "every_minute". Returns None if the
    schedule can't be parsed, in which case the job is not auto-run (it can
    still be triggered manually).
    """
    if not schedule:
        return None

    units = {"second": 1, "minute": 60, "hour": 3600}

    # e.g. "every_5_minutes"
    m = re.fullmatch(r"every_(\d+)_(second|minute|hour)s?", schedule.strip())
    if m:
        return int(m.group(1)) * units[m.group(2)]

    # e.g. "every_minute"
    m = re.fullmatch(r"every_(second|minute|hour)", schedule.strip())
    if m:
        return units[m.group(1)]

    return None


def run_job(job: AutomationJob, db):
    status = "success"
    output = ""
    started_at = _utcnow()

    try:
        if job.job_type == "http_ping":
            response = requests.get(job.target, timeout=5)
            output = f"Status: {response.status_code}"
            if response.status_code >= 400:
                status = "failed"

        elif job.job_type == "python_script":
            # SECURITY: only allow scripts inside the project /scripts folder
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            scripts_dir = os.path.join(project_root, "scripts")

            target_path = os.path.abspath(job.target)

            # Only allow paths under scripts_dir
            if not target_path.startswith(os.path.abspath(scripts_dir) + os.sep):
                raise ValueError(f"Blocked script path (must be inside {scripts_dir}): {target_path}")

            # Run the script using the same interpreter that's running this app
            result = subprocess.run(
                [sys.executable, target_path],
                capture_output=True,
                text=True,
                timeout=30,
            )

            output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
            if result.returncode != 0:
                status = "failed"

        else:
            status = "failed"
            output = "Unknown job type."

    except Exception as e:
        status = "failed"
        output = str(e)

    finished_at = _utcnow()

    log = JobRunLog(
        job_id=job.id,
        status=status,
        output=output,
        started_at=started_at,
        finished_at=finished_at,
        message=f"{job.job_type} job '{job.name}' {status}",
    )
    db.add(log)

    job.last_run_at = finished_at
    db.add(job)

    db.commit()


def _is_due(job: AutomationJob, now: datetime) -> bool:
    interval = parse_schedule(job.schedule)
    if interval is None:
        return False
    if job.last_run_at is None:
        return True
    return (now - job.last_run_at).total_seconds() >= interval


def scheduler_loop():
    """Runs forever in the background, running each job on its own schedule."""
    while True:
        db = SessionLocal()
        try:
            now = _utcnow()
            jobs = db.query(AutomationJob).filter_by(is_active=True).all()
            for job in jobs:
                if _is_due(job, now):
                    run_job(job, db)
        finally:
            db.close()

        time.sleep(TICK_SECONDS)


def start_scheduler():
    """Start scheduler thread alongside FastAPI."""
    thread = threading.Thread(target=scheduler_loop, daemon=True)
    thread.start()
