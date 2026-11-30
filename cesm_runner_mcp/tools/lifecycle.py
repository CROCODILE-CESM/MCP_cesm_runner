"""Tools for the CESM case lifecycle: setup, build, submit."""

import subprocess
from pathlib import Path

from .case_xml import case_xml_vars
from .container import CONTAINER_MACHINES, container_exec


def _run_case_script(
    case_dir: str,
    script: str,
    extra_args: list[str] | None = None,
    timeout: int = 7200,
    container: str = "",
) -> str:
    case = Path(case_dir).expanduser()
    cmd_str = f"./{script}" + (" " + " ".join(extra_args) if extra_args else "")

    if container:
        # A case not visible on the host was made inside the container (e.g.
        # /workspace/case), so it is already for the container's machine.
        if (case / "env_case.xml").exists():
            mach = case_xml_vars(case_dir, ["MACH"]).get("MACH")
            if mach not in CONTAINER_MACHINES:
                return (
                    f"ERROR: {case_dir} is a case for machine '{mach}', but "
                    f"CrocoDashContainer only runs cases for {', '.join(CONTAINER_MACHINES)}: "
                    f"'{mach}' modules, compilers and Macros don't exist inside it. "
                    "Bundle the case with bundle_case (CrocoDash MCP), then run it with "
                    "run_case_in_container, which forks it for ubuntu-latest in the "
                    "container. Or drop container= to run it on the host."
                )
        return container_exec(container, str(case), cmd_str)

    if not (case / "env_case.xml").exists():
        return f"ERROR: {case_dir} does not look like a CESM case"

    result = subprocess.run(
        [f"./{script}"] + (extra_args or []),
        cwd=case,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    output = result.stdout + ("\n" + result.stderr if result.stderr.strip() else "")
    if result.returncode != 0:
        output = f"FAILED (returncode={result.returncode}):\n" + output
    return output.strip()


def case_setup(case_dir: str, clean: bool = False, container: str = "") -> str:
    """
    Run ./case.setup for a CESM case.

    Generates namelists, batch scripts, and env_mach_specific.xml.
    Pass clean=True to run './case.setup --clean'.
    Pass container=<session_name> to run inside a CrocoDashContainer session (see
    start_container) -- only for cases made for the container's machine
    (ubuntu-latest), e.g. one run_case_in_container created. For a host case
    use bundle_case (CrocoDash MCP) → run_case_in_container instead.
    Must be run before case_build.
    """
    args = ["--clean"] if clean else []
    return _run_case_script(case_dir, "case.setup", args, container=container)


def case_build(
    case_dir: str,
    sharedlib_only: bool = False,
    model_only: bool = False,
    container: str = "",
) -> str:
    """
    Compile a CESM case (./case.build).

    Pass container=<session_name> to compile inside a CrocoDashContainer session, using
    its compilers and MPI with no queue wait. Only for cases made for the
    container's machine (ubuntu-latest); a host case (machine=derecho) is
    refused -- bundle it with bundle_case (CrocoDash MCP) and use
    run_case_in_container, which forks, builds and runs it in the container.

    On Derecho without a container this can take 10–30 minutes in a batch job.
    """
    args = []
    if sharedlib_only:
        args.append("--sharedlib-only")
    if model_only:
        args.append("--model-only")
    return _run_case_script(case_dir, "case.build", args, timeout=3600, container=container)


def case_submit(
    case_dir: str,
    no_batch: bool = False,
    resubmit: bool = False,
    container: str = "",
) -> str:
    """
    Submit a CESM case (./case.submit).

    Pass container=<session_name> to run inside a CrocoDashContainer session, for a
    case made for the container's machine (ubuntu-latest) -- e.g. resubmitting
    the /workspace/case run_case_in_container built. Also pass no_batch=True:
    the container has no PBS/slurm. Host cases are refused; use bundle_case
    (CrocoDash MCP) → run_case_in_container for them.
    """
    args = []
    if no_batch:
        args.append("--no-batch")
    if resubmit:
        args.append("--resubmit")
    return _run_case_script(case_dir, "case.submit", args, container=container)
