"""croc_run -- run a CrocoDash YAML config locally (Podman/crocontainer) or on Derecho (PBS).

One YAML config, two targets. The config is a normal `crocodash create --config`
file (CrocoDash.recipe) plus an optional `targets:` block of per-target overrides:

    targets:
      local:   {case: {...}}
      derecho:
        case: {...}                                  # merged into case:
        conda_env: /glade/work/me/conda-envs/CrocoDash
        pbs: {queue: develop, walltime: "02:00:00", select: "1:ncpus=8:mem=32GB"}
        ntasks: 4                                    # NTASKS (+ROOTPE=0) for all components
        run: {queue: develop, walltime: "00:30:00"}  # the model run's own batch request

croc_run always sets case.caseroot / case.inputdir from the run name, so the same
config works on both targets.

  local:   `podman run` of crocontainer with the resolved config mounted at
           /workspace/case_config.yaml; its run_case.sh creates, builds and runs.
  derecho: copies the config to GLADE and qsubs one pipeline job:
           crocodash create -> [ntasks] -> case.build -> [run queue] -> case.submit.
           From a laptop this goes over SSH (needs a live ControlMaster connection:
           `ssh derecho` once, approve Duo); on Derecho/Casper it runs directly.

Every run gets <runs_dir>/<name>/ with the resolved config, run.json and logs/.
runs_dir: the tool argument, else $CROC_RUNS_DIR, else ~/croc_runs.

Also a CLI: `croc-run run|status|logs|list|clean ...` (see `croc-run -h`).
"""

import argparse
import copy
import functools
import gzip
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

IMAGE = os.environ.get("CROC_IMAGE", "ghcr.io/crocodile-cesm/crocontainer:latest")
REMOTE_HOST = os.environ.get("CROC_REMOTE_HOST", "derecho")

LOCAL_CASE = {
    "cesmroot": "/workspace/CESM",
    "caseroot": "/workspace/case",  # crocontainer's run_case.sh requires these two
    "inputdir": "/workspace/inputdir",
    "machine": "ubuntu-latest",
    "project": "PROJ123",
}
DERECHO_PBS = {"queue": "develop", "walltime": "02:00:00", "select": "1:ncpus=8:mem=32GB"}


class CrocRunError(Exception):
    pass


# ---- where am I / how to reach Derecho ------------------------------------
def on_hpc() -> bool:
    """True when running on Derecho/Casper itself (no SSH needed)."""
    host = os.environ.get("NCAR_HOST", "") or socket.gethostname()
    return host.startswith(("derecho", "casper", "dec", "crhtc", "crlogin"))


def _sh(cmd, check=True, **kw):
    r = subprocess.run(cmd, text=True, capture_output=True, **kw)
    if check and r.returncode != 0:
        raise CrocRunError(f"command failed ({r.returncode}): {' '.join(map(str, cmd))}\n{r.stderr.strip()}")
    return r


def _remote(cmd: str, check=True):
    """Run a shell command on Derecho: directly on HPC, else over the SSH master."""
    if on_hpc():
        return _sh(["bash", "-lc", cmd], check=check)
    # BatchMode: fail fast instead of hanging on a Duo prompt.
    return _sh(["ssh", "-o", "BatchMode=yes", REMOTE_HOST, cmd], check=check)


def _rpath(path: str) -> str:
    """rsync spelling of a Derecho path from wherever we are."""
    return path if on_hpc() else f"{REMOTE_HOST}:{path}"


def _require_remote():
    if on_hpc():
        return
    if _sh(["ssh", "-O", "check", REMOTE_HOST], check=False).returncode != 0:
        raise CrocRunError(
            f"No SSH master connection to {REMOTE_HOST}. Run `ssh {REMOTE_HOST}` once, "
            "approve Duo, then retry (needs ControlMaster/ControlPersist in ~/.ssh/config)."
        )


def _remote_env() -> dict:
    """$HOME, $PROJECT and $USER on Derecho, in one round trip."""
    out = _remote('echo "$HOME"; echo "${PROJECT:-}"; echo "$USER"').stdout.splitlines()
    home, project, user = (out + ["", "", ""])[:3]
    return {"home": home.strip(), "project": project.strip(), "user": user.strip()}


# ---- runs dir / run records -----------------------------------------------
def _runs(runs_dir: str = "") -> Path:
    return Path(runs_dir or os.environ.get("CROC_RUNS_DIR", "~/croc_runs")).expanduser()


def _load_run(name, runs_dir=""):
    p = _runs(runs_dir) / name / "run.json"
    if not p.exists():
        raise CrocRunError(f"no run named {name!r} (looked for {p})")
    return json.loads(p.read_text())


def _save_run(rdir: Path, info: dict):
    (rdir / "run.json").write_text(json.dumps(info, indent=2) + "\n")


def _deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def resolve_config(config_path, target, name, remote_env=None):
    """Return (case config for `crocodash create`, target options) for one target."""
    cfg = yaml.safe_load(Path(config_path).expanduser().read_text())
    targets = cfg.pop("targets", {}) or {}
    tcfg = targets.get(target, {}) or {}
    cfg["case"] = _deep_merge(cfg.get("case", {}), tcfg.get("case"))
    if target == "local":
        cfg["case"].update(LOCAL_CASE)
        return cfg, tcfg
    env = remote_env or {"home": "~", "project": "", "user": ""}
    home = env["home"]
    defaults = {"cesmroot": f"{home}/work/installs/CESM_crocodash", "machine": "derecho"}
    if env["project"]:
        defaults["project"] = env["project"]
    cfg["case"] = {**defaults, **cfg["case"]}
    if "project" not in cfg["case"]:
        raise CrocRunError("no case.project in the config and $PROJECT is unset on Derecho")
    cfg["case"]["caseroot"] = f"{home}/croc_cases/{name}"
    cfg["case"]["inputdir"] = f"{home}/scratch/croc_input/{name}"
    opts = {
        "conda_env": tcfg.get("conda_env", f"{home}/work/conda-envs/CrocoDash"),
        "pbs": {**DERECHO_PBS, **(tcfg.get("pbs") or {})},
        "ntasks": tcfg.get("ntasks"),
        "run": tcfg.get("run") or {},
    }
    return cfg, opts


PBS_TEMPLATE = """#!/bin/bash
#PBS -N croc_{name}
#PBS -A {account}
#PBS -q {queue}
#PBS -l select={select}
#PBS -l walltime={walltime}
#PBS -j oe
#PBS -o {rdir}/pipeline.log
set -euo pipefail
export PATH={env}/bin:$PATH
# conda activation would set this; a stale value (e.g. from ~/.bashrc) breaks esmpy
export ESMFMKFILE={env}/lib/esmf.mk
stage() {{ echo "[croc_run] $1 $(date -Is)"; }}
stage create
crocodash create --config {rdir}/case_config.yaml --override
cd {caseroot}
{ntasks_block}stage build
./case.build
{run_block}stage submit
./case.submit
stage done
"""


def render_pbs(name, cfg, opts, remote_dir) -> str:
    pbs = opts["pbs"]
    # Small grids can't use Derecho's default 128-task layout, which also puts OCN
    # at ROOTPE=128: reset every root PE too, or NTASKS=1 still spans 2 nodes.
    ntasks = opts.get("ntasks")
    ntasks_block = (
        f"stage ntasks\n./xmlchange NTASKS={int(ntasks)},ROOTPE=0\n./case.setup --reset\n" if ntasks else ""
    )
    # The model run's own batch request. CESM's default on Derecho is exclusive cpu
    # nodes for 12 h, which can queue for hours for a small run.
    run = opts.get("run") or {}
    changes = [f"JOB_QUEUE={run['queue']}"] if run.get("queue") else []
    changes += [f"JOB_WALLCLOCK_TIME={run['walltime']}"] if run.get("walltime") else []
    run_block = f"./xmlchange --subgroup case.run {','.join(changes)} --force\n" if changes else ""
    return PBS_TEMPLATE.format(
        name=name, account=pbs.get("account", cfg["case"]["project"]), queue=pbs["queue"],
        select=pbs["select"], walltime=pbs["walltime"], rdir=remote_dir, env=opts["conda_env"],
        caseroot=cfg["case"]["caseroot"], ntasks_block=ntasks_block, run_block=run_block,
    )


# ---- MCP tools -------------------------------------------------------------
def _tool(fn):
    """Return errors as text (MCP) instead of raising."""

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except CrocRunError as e:
            return f"ERROR: {e}"

    wrapper.__name__ = fn.__name__.lstrip("_")  # MCP tool name: croc_run, not _croc_run
    return wrapper


def _croc_run(config_path: str, target: str, name: str = "", force: bool = False, runs_dir: str = "",
              inputdata_dir: str = "", local_scratch: str = "") -> str:
    """
    Run a CrocoDash YAML case config end to end on `target` ("local" or "derecho").

    local: Podman + crocontainer (create -> build -> run, 1 MPI task). Needs Podman and
      NYF inputdata (inputdata_dir, default $CROC_INPUTDATA or ~/cesm_nyf_inputdata).
      The container can't download forcing data: use product_name: reference_ocean.
    derecho: qsubs a pipeline job (crocodash create -> case.build -> case.submit). From a
      laptop it needs a live SSH master connection to Derecho.

    The config may carry a `targets:` block with per-target overrides (case, conda_env,
    pbs, ntasks, run). Returns where the run is recorded and the job/container id.
    Follow up with croc_run_status / croc_run_logs.
    """
    if target not in ("local", "derecho"):
        raise CrocRunError("target must be 'local' or 'derecho'")
    name = name or Path(config_path).stem
    rdir = _runs(runs_dir) / name
    if rdir.exists() and not force:
        raise CrocRunError(f"{rdir} exists; pass force=True to reuse the name or pick another name")
    env = None
    if target == "derecho":
        _require_remote()
        env = _remote_env()
    cfg, opts = resolve_config(config_path, target, name, env)
    rdir.mkdir(parents=True, exist_ok=True)
    cfg_file = rdir / "case_config.yaml"
    cfg_file.write_text(
        f"# resolved by croc_run from {config_path} for target={target}\n" + yaml.safe_dump(cfg, sort_keys=False)
    )
    info = {"name": name, "target": target, "source_config": str(Path(config_path).expanduser().resolve()),
            "created": datetime.now().isoformat(timespec="seconds")}
    if target == "local":
        return _run_local(name, rdir, cfg_file, info, inputdata_dir, local_scratch)
    return _run_derecho(name, rdir, cfg_file, cfg, opts, info, env)


def _run_local(name, rdir, cfg_file, info, inputdata_dir, local_scratch):
    if not shutil.which("podman"):
        raise CrocRunError("target=local needs Podman on this machine (use the laptop instance of this server)")
    inputdata = Path(inputdata_dir or os.environ.get("CROC_INPUTDATA", "~/cesm_nyf_inputdata")).expanduser()
    if not inputdata.exists():
        raise CrocRunError(f"inputdata dir {inputdata} missing: run crocontainer's scripts/download_nyf_inputdata.sh")
    scratch = Path(local_scratch or os.environ.get("CROC_LOCAL_SCRATCH", "~/croc_local_scratch")).expanduser() / name
    scratch.mkdir(parents=True, exist_ok=True)
    cname = f"croc-{name}"
    _sh(["podman", "rm", "-f", cname], check=False)
    r = _sh(["podman", "run", "-d", "--name", cname,
             "-v", f"{inputdata}:/root/cesm/inputdata",
             "-v", f"{scratch}:/root/cesm/scratch",
             "-v", f"{cfg_file.resolve()}:/workspace/case_config.yaml:ro",
             IMAGE, "bash", "/workspace/run_case.sh"])
    info.update(container=cname, container_id=r.stdout.strip()[:12], scratch=str(scratch),
                rundir=str(scratch / "case" / "run"))
    _save_run(rdir, info)
    return f"started container {cname} (record: {rdir}). Follow: podman logs -f {cname}"


def _run_derecho(name, rdir, cfg_file, cfg, opts, info, env):
    remote_dir = f"{env['home']}/croc_cases/croc_run/{name}"
    script = rdir / "pipeline.pbs"
    script.write_text(render_pbs(name, cfg, opts, remote_dir))
    _remote(f"mkdir -p {shlex.quote(remote_dir)} && rm -f {shlex.quote(remote_dir)}/pipeline.log")
    _sh(["rsync", "-a", str(cfg_file), str(script), _rpath(remote_dir) + "/"])
    job = _remote(f"cd {shlex.quote(remote_dir)} && qsub pipeline.pbs").stdout.strip()
    info.update(host="local" if on_hpc() else REMOTE_HOST, remote_dir=remote_dir,
                caseroot=cfg["case"]["caseroot"], inputdir=cfg["case"]["inputdir"], pipeline_job=job)
    _save_run(rdir, info)
    return f"submitted pipeline job {job} (create -> build -> case.submit); record: {rdir}"


def _croc_run_status(name: str, runs_dir: str = "") -> str:
    """Status of a croc_run run: container state (local) or PBS job + pipeline stage + CaseStatus (derecho)."""
    info = _load_run(name, runs_dir)
    if info["target"] == "local":
        r = _sh(["podman", "inspect", info["container"], "--format",
                 "{{.State.Status}} exit={{.State.ExitCode}} started={{.State.StartedAt}}"], check=False)
        tail = _sh(["podman", "logs", "--tail", "5", info["container"]], check=False)
        state = r.stdout.strip() or f"container {info['container']} not found (cleaned?)"
        return state + "\n" + (tail.stdout + tail.stderr).strip()
    _require_remote()
    jobnum = info["pipeline_job"].split(".")[0]  # qstat -f rejects the full desched1 id
    r = _remote(f"qstat -x -f {jobnum} 2>/dev/null | grep -E 'job_state|Exit_status'; "
                f"grep '\\[croc_run\\]' {info['remote_dir']}/pipeline.log 2>/dev/null | tail -1; "
                f"tail -n 4 {info['caseroot']}/CaseStatus 2>/dev/null", check=False)
    return r.stdout.strip() or "no status yet"


def _croc_run_logs(name: str, runs_dir: str = "") -> str:
    """Copy a run's logs (pipeline log, CaseStatus, component logs, archived logs) into <run>/logs/, decompressed."""
    info = _load_run(name, runs_dir)
    out = _runs(runs_dir) / name / "logs"
    out.mkdir(exist_ok=True)
    if info["target"] == "local":
        r = _sh(["podman", "logs", info["container"]], check=False)
        (out / "container.log").write_text(r.stdout + r.stderr)
        rundir = Path(info["rundir"])
        if rundir.exists():
            for f in rundir.glob("*.log*"):
                shutil.copy2(f, out / f.name)
    else:
        _require_remote()
        q = _remote(f"cd {info['caseroot']} && ./xmlquery RUNDIR --value && echo && ./xmlquery DOUT_S_ROOT --value",
                    check=False).stdout.split("\n")
        rundir, archive = [s.strip() for s in (q + ["", ""])[:2]]
        srcs = [f"{info['remote_dir']}/pipeline.log", f"{info['caseroot']}/CaseStatus"]
        _sh(["rsync", "-a", *[_rpath(s) for s in srcs], str(out)], check=False)
        if rundir:
            _sh(["rsync", "-a", "--include=*.log*", "--exclude=*", _rpath(rundir) + "/", str(out)], check=False)
        if archive:  # st_archive moves logs out of RUNDIR when the run ends
            _sh(["rsync", "-a", _rpath(archive) + "/logs/", str(out)], check=False)
    for f in out.glob("*.gz"):  # CESM gzips logs at the end of a run
        f.with_suffix("").write_bytes(gzip.decompress(f.read_bytes()))
        f.unlink()
    return f"logs in {out}:\n" + "\n".join(sorted(p.name for p in out.iterdir()))


def _croc_run_list(runs_dir: str = "") -> str:
    """List croc_run runs recorded under runs_dir."""
    rows = []
    for p in sorted(_runs(runs_dir).glob("*/run.json")):
        i = json.loads(p.read_text())
        rows.append(f"{i['name']:30s} {i['target']:8s} {i['created']}")
    return "\n".join(rows) or f"no runs under {_runs(runs_dir)}"


def _croc_run_clean(name: str, runs_dir: str = "") -> str:
    """Remove a local run's stopped container (its scratch output is kept). Derecho runs are left alone."""
    info = _load_run(name, runs_dir)
    if info["target"] != "local":
        return f"derecho runs are not cleaned automatically; caseroot: {info['caseroot']}"
    _sh(["podman", "rm", "-f", info["container"]], check=False)
    return f"removed container {info['container']} (scratch kept at {info['scratch']})"


croc_run = _tool(_croc_run)
croc_run_status = _tool(_croc_run_status)
croc_run_logs = _tool(_croc_run_logs)
croc_run_list = _tool(_croc_run_list)
croc_run_clean = _tool(_croc_run_clean)


# ---- CLI -------------------------------------------------------------------
def main(argv=None):
    p = argparse.ArgumentParser(prog="croc-run", description=__doc__.split("\n")[0])
    p.add_argument("--runs-dir", default="", help="default: $CROC_RUNS_DIR or ~/croc_runs")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a config on a target")
    r.add_argument("config")
    r.add_argument("--target", choices=["local", "derecho"], required=True)
    r.add_argument("--name", default="")
    r.add_argument("--force", action="store_true")
    for n in ("status", "logs", "clean"):
        sub.add_parser(n).add_argument("name")
    sub.add_parser("list")
    a = p.parse_args(argv)
    try:
        if a.cmd == "run":
            out = _croc_run(a.config, a.target, a.name, a.force, a.runs_dir)
        elif a.cmd == "list":
            out = _croc_run_list(a.runs_dir)
        else:
            out = {"status": _croc_run_status, "logs": _croc_run_logs, "clean": _croc_run_clean}[a.cmd](
                a.name, a.runs_dir)
    except CrocRunError as e:
        sys.exit(f"ERROR: {e}")
    print(out)


if __name__ == "__main__":
    main()
