"""Tools for inspecting CESM cases — listing, status, input data."""

import os
import subprocess
from pathlib import Path

from .case_xml import case_xml_vars


def list_cases(search_root: str, max_depth: int = 4) -> str:
    """
    Walk a directory tree and return all CESM case directories found.

    A directory is identified as a CESM case if it contains env_case.xml
    (a fresh create_newcase has no CaseStatus until its first xmlchange).
    Returns a newline-separated list of absolute paths.
    """
    root = Path(search_root).expanduser()
    if not root.exists():
        return f"ERROR: {search_root} does not exist"

    cases = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        if depth > max_depth:
            dirnames.clear()
            continue
        if "env_case.xml" in filenames:
            cases.append(dirpath)
            dirnames.clear()  # don't recurse into case dirs

    if not cases:
        return f"No CESM cases found under {search_root}"
    return "\n".join(sorted(cases))


def get_case_status(case_dir: str) -> str:
    """
    Return the full build/run/submit status of a CESM case.

    Reads the CaseStatus log and the case's env_*.xml to report what steps are complete.
    """
    case = Path(case_dir).expanduser()
    if not (case / "env_case.xml").exists():
        return f"ERROR: No env_case.xml found in {case_dir} — is this a CESM case?"

    status_file = case / "CaseStatus"
    status_text = (
        status_file.read_text() if status_file.exists() else "(no CaseStatus yet)\n"
    )

    # Read the XML directly: ./xmlquery refuses to run off the case's machine
    summary_vars = [
        "CASE",
        "COMPSET",
        "GRID",
        "MACH",
        "RUNDIR",
        "RUN_STARTDATE",
        "STOP_OPTION",
        "STOP_N",
    ]
    values = case_xml_vars(case_dir, summary_vars)
    xml_lines = [f"{var}: {values[var]}" for var in summary_vars if var in values]

    output = "=== CaseStatus ===\n" + status_text
    if xml_lines:
        output += "\n\n=== Key config ===\n" + "\n".join(xml_lines)
    return output


def check_input_data(case_dir: str) -> str:
    """
    Verify that all required input data files are staged for this CESM case.

    Runs ./check_input_data from the case directory and returns the output.
    This will report any missing files that need to be downloaded before the run.
    """
    case = Path(case_dir).expanduser()
    if not (case / "env_case.xml").exists():
        return f"ERROR: {case_dir} does not look like a CESM case"

    result = subprocess.run(
        ["./check_input_data"],
        cwd=case,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    return output if output.strip() else "check_input_data produced no output (returncode={})".format(result.returncode)
