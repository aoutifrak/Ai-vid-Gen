"""Separate worker process for executing queued API jobs."""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

from api.services.job_store import JobStore
from pipeline.config import PROJECT_ROOT

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("api.worker")


def _build_main_command(payload: dict) -> list[str]:
    cmd = ["python3", "main.py"]
    if payload.get("fresh"):
        cmd.append("--fresh")
    if payload.get("headless"):
        cmd.append("--headless")
    profile = payload.get("profile")
    if profile:
        cmd.extend(["--profile", str(profile)])

    prompt_path = payload.get("prompt_path")
    if prompt_path:
        cmd.extend(["--prompt", str(prompt_path)])

    return cmd


def _run_main(payload: dict) -> dict:
    cmd = _build_main_command(payload)
    logger.info("Running: %s", " ".join(cmd))

    proc = subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )

    tail_lines = 120
    stdout_tail = "\n".join(proc.stdout.splitlines()[-tail_lines:])
    stderr_tail = "\n".join(proc.stderr.splitlines()[-tail_lines:])

    return {
        "exit_code": proc.returncode,
        "command": cmd,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }


def run_forever(poll_interval: float = 2.0) -> None:
    store = JobStore(PROJECT_ROOT / "data")
    logger.info("Worker started; polling queue every %.1fs", poll_interval)

    while True:
        job = store.pop_next_queued()
        if not job:
            time.sleep(poll_interval)
            continue

        job_id = job["job_id"]
        job_type = job["job_type"]
        payload = job.get("payload", {})
        logger.info("Picked %s (%s)", job_id, job_type)

        try:
            result = _run_main(payload)
            if result["exit_code"] == 0:
                store.mark_completed(job_id, result=result)
                logger.info("Completed %s", job_id)
            else:
                err = f"main.py failed with exit code {result['exit_code']}"
                store.mark_failed(job_id, err)
                logger.error("Failed %s: %s", job_id, err)
        except Exception as exc:
            logger.exception("Worker crashed job %s", job_id)
            store.mark_failed(job_id, str(exc))


if __name__ == "__main__":
    run_forever()
