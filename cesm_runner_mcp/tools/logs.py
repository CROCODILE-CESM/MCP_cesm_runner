"""Tools for monitoring CESM run logs and job queue status."""

import gzip
import shutil
import subprocess
import re
from pathlib import Path

from .case_xml import case_dir_var


def log_dirs(case_dir: str) -> list[Path]:
    """Existing dirs a case's logs can be in: case_dir, its RUNDIR
    ($CIME_OUTPUT_ROOT/$CASE/run by default, usually on scratch) and
    DOUT_S_ROOT/logs, where st_archive moves the (gzipped) logs of a
    successful run."""
    case = Path(case_dir).expanduser()
    dirs = [case, case / "run", case_dir_var(case_dir, "RUNDIR")]
    archive = case_dir_var(case_dir, "DOUT_S_ROOT")
    if archive is not None:
        dirs.append(archive / "logs")
    return list(dict.fromkeys(d.resolve() for d in dirs if d and d.exists()))


def tail_log(case_dir: str, component: str = "cesm", lines: int = 100) -> str:
    """
    Return the most recent lines from a CESM run log.

    Searches the case directory, its RUNDIR ($CIME_OUTPUT_ROOT/$CASE/run by
    default, usually on scratch) and DOUT_S_ROOT/logs, where st_archive moves
    the (gzipped) logs of a successful run.
    component: one of 'cesm', 'ocn', 'atm', 'ice', 'rof', or 'all' to show all logs found.
    Returns the last <lines> lines of the most recently modified matching log.
    """
    case = Path(case_dir).expanduser()
    if not case.exists():
        return f"ERROR: {case_dir} does not exist"

    candidates = []
    for d in log_dirs(case_dir):
        if component == "all":
            candidates.extend(d.glob("*.log*"))
            candidates.extend(d.glob("*/*.log*"))
        else:
            candidates.extend(d.glob(f"{component}.log*"))
            candidates.extend(d.glob(f"*{component}*.log*"))

    if not candidates:
        return (
            f"No {component} log files found in {case_dir}, its RUNDIR or archived logs"
        )

    # Most recently modified log
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    log_file = candidates[0]

    if log_file.suffix == ".gz":
        with gzip.open(log_file, "rt", errors="replace") as f:
            text = "\n".join(f.read().splitlines()[-lines:])
    else:
        result = subprocess.run(
            ["tail", f"-{lines}", str(log_file)],
            capture_output=True,
            text=True,
        )
        text = result.stdout
    header = f"=== {log_file} (last {lines} lines) ===\n"
    return header + (text or "(empty)")


def get_job_status(case_dir: str) -> str:
    """
    Check the PBS/slurm batch queue status for the most recent job submitted from this case.

    Reads the CaseStatus log to extract the job ID, then queries the scheduler.
    Returns job state (R=running, Q=queued, C=complete, F=failed) and resource usage.
    """
    case = Path(case_dir).expanduser()
    status_file = case / "CaseStatus"
    if not status_file.exists():
        return f"ERROR: {case_dir} does not look like a CESM case"

    status_text = status_file.read_text()

    # Extract the most recent job ID from CaseStatus. CIME 6 logs
    # "case.submit success case.run:7809699.desched1, case.st_archive:...";
    # older CIME logged "job id is 12345..." or "Submitted batch job NNNN".
    job_ids = (
        re.findall(r"case\.run:([^,\s]+)", status_text)
        or re.findall(r"job id(?:\s+is)?\s+(\S+)", status_text, re.IGNORECASE)
        or re.findall(r"[Ss]ubmitted.*?(\d{5,})", status_text)
    )
    if not job_ids:
        return "Could not find a job ID in CaseStatus. Has case_submit been run?\n\nCaseStatus tail:\n" + "\n".join(status_text.splitlines()[-20:])

    job_id = job_ids[-1]

    # Try qstat (PBS/Derecho), then squeue (slurm) -- whichever is installed
    for cmd in (
        ["qstat", "-xf", job_id],
        ["squeue", "--job", job_id, "--format=%i %j %T %M %l %R"],
    ):
        if not shutil.which(cmd[0]):
            continue
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            return f"Job {job_id}:\n{result.stdout}"

    return f"Job ID {job_id} found in CaseStatus but not in PBS or slurm queue (may have completed or failed)."
