"""Resource handlers for cesm:// URIs."""

from cesm_runner_mcp.tools.config import xmlquery
from cesm_runner_mcp.tools.inspect import get_case_status
from cesm_runner_mcp.tools.logs import log_dirs

try:
    from fastmcp.resources import ResourceSecurity

    # fastmcp>=4 screens template params and rejects absolute paths by default,
    # but case_dir *is* an absolute case path.
    _CASE_DIR_OPTS = {"security": ResourceSecurity(exempt_params={"case_dir"})}
except ImportError:  # older fastmcp: no screening
    _CASE_DIR_OPTS = {}


def register_resources(mcp):

    # {case_dir*} spans "/"-separated segments: cesm://case//abs/case_dir/env
    @mcp.resource("cesm://case/{case_dir*}/env", **_CASE_DIR_OPTS)
    def case_env(case_dir: str) -> str:
        """All XML configuration variables for a CESM case (xmlquery --listall)."""
        return xmlquery(case_dir, "--listall")

    @mcp.resource("cesm://case/{case_dir*}/status", **_CASE_DIR_OPTS)
    def case_status_resource(case_dir: str) -> str:
        """CaseStatus log plus key XML config (get_case_status)."""
        return get_case_status(case_dir)

    @mcp.resource("cesm://case/{case_dir*}/logs", **_CASE_DIR_OPTS)
    def case_logs(case_dir: str) -> str:
        """Log files in the case dir, its RUNDIR and DOUT_S_ROOT/logs."""
        logs = []
        for d in log_dirs(case_dir):
            for p in sorted(d.glob("*.log*")):
                stat = p.stat()
                logs.append(f"{p}  ({stat.st_size} bytes, mtime={stat.st_mtime:.0f})")
        return "\n".join(logs) if logs else f"No log files found for {case_dir}"
