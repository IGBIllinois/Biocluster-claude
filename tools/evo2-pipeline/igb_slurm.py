"""Build, validate and submit Slurm jobs on IGB Biocluster 4.

Backs the SlurmBuilder notebook. Importable and testable on its own — the GUI is a
thin widget layer over these functions, so everything here can be unit-tested without
a notebook or a cluster.

Design notes
------------
* Partition facts are imported from ``skills/igb-cluster/kernel.py`` so the tool and
  the skills cannot drift apart. If that file is missing, a copy is used and
  ``PARTITION_SOURCE`` says so.
* Connections shell out to ``ssh <alias>``, inheriting the user's ~/.ssh/config, keys
  and agent. No passwords are read, stored or prompted for, and there is no third-party
  SSH dependency.
* Every generated script is LF-terminated, always carries a wall limit, guards TMPDIR
  and tees to run.log — four things that have actually bitten people on this cluster.
"""

from __future__ import annotations

import base64
import os
import pathlib
import re
import shlex
import subprocess
import sys

__all__ = [
    "PARTITIONS", "PARTITION_SOURCE", "DEFAULT_TIME_MIN",
    "build_script", "validate", "Cluster", "SubmitResult", "parse_module_avail",
]

DEFAULT_TIME_MIN = 240


# --------------------------------------------------------------------------- facts
def _find_kernel_py():
    """Locate skills/igb-cluster/kernel.py by walking up from this file AND the cwd.

    Returns (path, [places searched]). Being explicit about where it looked matters:
    a silent fallback to copied numbers is how a tool drifts away from the skills it
    is supposed to agree with.
    """
    rel = pathlib.Path("skills") / "igb-cluster" / "kernel.py"
    tried, seen = [], set()
    starts = []
    try:
        starts.append(pathlib.Path(__file__).resolve().parent)
    except NameError:
        pass
    starts.append(pathlib.Path.cwd().resolve())
    for start in starts:
        for base in [start] + list(start.parents)[:6]:
            cand = base / rel
            if str(cand) in seen:
                continue
            seen.add(str(cand))
            tried.append(str(cand))
            if cand.exists():
                return cand, tried
    return None, tried


def _load_partitions():
    """Import the partition table from the skills kernel, or fall back to a copy."""
    cand, tried = _find_kernel_py()
    if cand is not None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_igb_kernel", cand)
        mod = importlib.util.module_from_spec(spec)
        old = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = old
        return dict(mod.IGB_PARTITIONS), str(cand)
    return {
        "normal": {"cpus_per_node": 128, "mem_ceiling_mb": 2_000_000, "gpus_per_node": 0,
                   "gpu_type": None, "total_nodes": 7, "opened_by": "biocluster_queue"},
        "gpu": {"cpus_per_node": 32, "mem_ceiling_mb": 250_000, "gpus_per_node": 2,
                "gpu_type": "A40", "total_nodes": 3, "opened_by": "biocluster_queue"},
    }, ("built-in fallback copy — skills/igb-cluster/kernel.py not found. These numbers "
        "were correct on 2026-11-09 but are NOT linked to the skills, so they can go "
        "stale. Run the notebook from inside the repo checkout to link them. Searched:\n  "
        + "\n  ".join(tried[:8]))


PARTITIONS, PARTITION_SOURCE = _load_partitions()


# ----------------------------------------------------------------------- validation
#
# Each rule below is a failure someone already paid for on this cluster. See
# skills/igb-cluster/references/failures.md.

_BUILD_ENV = re.compile(
    r"(?<![\w-])(pip\s+install|pip3\s+install|conda\s+(create|install)|"
    r"python\s+-m\s+venv|apptainer\s+build|singularity\s+build|"
    r"mamba\s+(create|install))(?![\w-])", re.I)
_PIPED_MODULE = re.compile(r"module\s+(load|add)\s+\S+[^\n]*?(\||\$\()")
_NET = re.compile(r"(?<![\w-])(wget|curl|git\s+clone|nextflow\s+pull|"
                  r"huggingface-cli\s+download|aws\s+s3\s+(cp|sync))(?![\w-])", re.I)


def _parse_walltime(t):
    """Return minutes for a Slurm time string, or None if unparseable."""
    t = (t or "").strip()
    if not t:
        return None
    if re.fullmatch(r"\d+", t):
        return int(t)
    m = re.fullmatch(r"(?:(\d+)-)?(\d+):(\d{1,2})(?::(\d{1,2}))?", t)
    if not m:
        return None
    d, hh, mm, ss = (int(x) if x else 0 for x in m.groups())
    return d * 1440 + hh * 60 + mm + (1 if ss else 0)


def validate(partition, cpus, mem_gb, gpus, walltime, body, nodes=1):
    """Return (errors, warnings). Errors block submission; warnings do not."""
    errors, warnings = [], []

    if partition not in PARTITIONS:
        errors.append(
            "Partition %r is not one an ordinary account can submit to. Use %s. Other "
            "partitions appear in `sinfo -a` but reject your jobs — an idle node you "
            "cannot submit to is not capacity."
            % (partition, " or ".join(sorted(PARTITIONS))))
        return errors, warnings

    p = PARTITIONS[partition]
    ceiling_gb = p["mem_ceiling_mb"] // 1000

    if cpus < 1:
        errors.append("CPUs must be at least 1.")
    if cpus > p["cpus_per_node"] * max(1, nodes):
        errors.append("%d CPUs exceeds %s's %d per node." % (cpus, partition, p["cpus_per_node"]))
    if mem_gb > ceiling_gb:
        errors.append(
            "--mem=%dg exceeds the node ceiling on %s (%d g). This does NOT error at "
            "submit time — the job pends forever with Reason=Resources and no message. "
            "It is the one silent failure on this cluster."
            % (mem_gb, partition, ceiling_gb))
    if gpus and p["gpus_per_node"] == 0:
        errors.append("%s has no GPUs. Use -p gpu for GPU work." % partition)
    if gpus > p["gpus_per_node"]:
        errors.append("%s has %d GPU(s) per node; %d requested."
                      % (partition, p["gpus_per_node"], gpus))
    if p["gpus_per_node"] > 0 and gpus >= p["gpus_per_node"]:
        warnings.append(
            "Requesting every GPU on the node. Site policy asks for --gres=gpu:1 — "
            "three GPU nodes serve the whole institute.")

    mins = _parse_walltime(walltime)
    if mins is None:
        errors.append(
            "Wall time %r is not a valid Slurm time (use HH:MM:SS or D-HH:MM:SS). It "
            "cannot be left empty: both partitions report DefaultTime=NONE and "
            "MaxTime=UNLIMITED, so a job without -t runs until it finishes, fails, or "
            "is cancelled." % walltime)
    elif mins > 14 * 1440:
        warnings.append("Wall limit is %.1f days. Allowed, but check it is intended."
                        % (mins / 1440))

    if not (body or "").strip():
        errors.append("The job body is empty.")

    if _BUILD_ENV.search(body or ""):
        errors.append(
            "The body builds an environment (pip/conda/venv/container build). Compute "
            "nodes have NO internet, so this fails there. Build it on the login node "
            "first, then load it in the job.")
    if _PIPED_MODULE.search(body or ""):
        errors.append(
            "`module load` appears piped or command-substituted. That runs it in a "
            "subshell and silently discards the load — you then fall through to the "
            "system python. Run `module load` bare on its own line.")
    if _NET.search(body or ""):
        warnings.append(
            "The body looks like it downloads something. Compute nodes have no "
            "internet; stage it on the login node first.")
    if "\r" in (body or ""):
        warnings.append("Body contains carriage returns; they will be stripped (CRLF "
                        "breaks job scripts on this cluster).")
    return errors, warnings


# -------------------------------------------------------------------------- builder
def build_script(jobname="job", partition="normal", nodes=1, cpus=8, mem_gb=16,
                 gpus=0, walltime="04:00:00", modules=(), venv="", body="",
                 email="", logname="run.log"):
    """Return a complete, policy-conforming job script with LF line endings."""
    L = [
        "#!/bin/bash",
        "#SBATCH -J %s" % jobname,
        "#SBATCH -p %s" % partition,
        "#SBATCH -N %d" % nodes,
        "#SBATCH -n %d" % cpus,
        "#SBATCH --mem=%dg" % mem_gb,
    ]
    if gpus:
        L.append("#SBATCH --gres=gpu:%d" % gpus)
    # Always emitted: DefaultTime=NONE here, so omitting -t means an unbounded job.
    L.append("#SBATCH -t %s" % walltime)
    if email.strip():
        L += ["#SBATCH --mail-user=%s" % email.strip(), "#SBATCH --mail-type=END,FAIL"]

    L += [
        "",
        'cd "$SLURM_SUBMIT_DIR"',
        "",
        "# slurm-<jobid>.out is not harvested by tooling; tee everything to a named log.",
        'exec > >(tee -a "./%s") 2>&1' % logname,
        "TEE_PID=$!   # waited for at the end, so the last lines (the error) reach the log",
        "",
        "# Slurm gives the job a node-local /scratch/$SLURM_JOB_ID and sets TMPDIR to it;",
        "# on the login node TMPDIR is unset. This form is correct in both places.",
        ': "${TMPDIR:=$PWD/tmp}"; mkdir -p "$TMPDIR"; export TMPDIR',
        'export MPLCONFIGDIR="$PWD/.mplcache"',
        "",
        "module purge",
    ]
    for m in [m.strip() for m in modules if m and m.strip()]:
        L.append("module load %s" % m)            # bare, never piped
    if venv.strip():
        v = venv.strip()
        if v.startswith("~"):                     # a tilde in quotes is not expanded by bash
            v = "$HOME" + v[1:]
        L.append('source "%s/bin/activate"' % v)

    L += [
        "",
        'echo "node=$(hostname) job=$SLURM_JOB_ID start=$(date -Is)"',
        "",
        (body or "").replace("\r\n", "\n").replace("\r", "\n").strip(),
        "rc=$?",
        "",
        'echo "exit=$rc end=$(date -Is)"',
        "# Slurm kills leftover processes when the script ends; let tee flush first.",
        'exec >&- 2>&-; wait "$TEE_PID" 2>/dev/null',
        "exit $rc",
    ]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- modules
def parse_module_avail(text):
    """Turn `module -t avail` output (Lmod or Tcl) into a sorted, de-duplicated list.

    Drops path headers ("/opt/modulefiles:"), bare directory lines ("gcc/"), markers
    such as "(default)" / "(D)" / "<aL>", and blank or error lines.
    """
    names = set()
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.endswith(":") or s.endswith("/") or " " in s:
            continue                       # headers, directories, prose/error lines
        s = re.sub(r"(\([^)]*\)|<[^>]*>)+$", "", s)
        if s and not s.startswith(("-", "/")):
            names.add(s)
    return sorted(names, key=str.lower)


# ------------------------------------------------------------------------- transport
class SubmitResult(object):
    def __init__(self, ok, job_id=None, stdout="", stderr="", script_path=""):
        self.ok, self.job_id = ok, job_id
        self.stdout, self.stderr, self.script_path = stdout, stderr, script_path

    def __repr__(self):
        return ("SubmitResult(ok=%r, job_id=%r, script_path=%r)"
                % (self.ok, self.job_id, self.script_path))


class Cluster(object):
    """Run commands on the cluster through the system ssh client.

    `alias` is whatever you type after `ssh` at a shell: a Host alias from your
    ~/.ssh/config or a full user@hostname. It is only needed off-cluster. Your
    ~/.ssh/config, keys and agent are inherited; nothing is stored here.
    """

    def __init__(self, alias="", timeout=120, mode="auto"):
        """mode: 'auto' | 'local' | 'ssh'.

        'auto' runs commands directly when `sbatch` is already on PATH — i.e. when the
        notebook is running ON the cluster (a Jupyter server on a login node, or inside
        an interactive job). Otherwise it goes over ssh.
        """
        import shutil as _sh
        self.alias, self.timeout = (alias or "").strip(), timeout
        if mode == "auto":
            mode = "local" if _sh.which("sbatch") else "ssh"
        if mode not in ("local", "ssh"):
            raise ValueError("mode must be 'auto', 'local' or 'ssh'")
        self.mode = mode

    @property
    def where(self):
        return ("running ON the cluster (direct, no ssh)" if self.mode == "local"
                else "running off-cluster via ssh %s" % self.alias)

    def run(self, command, timeout=None):
        """Run a command. Returns (rc, stdout, stderr)."""
        if self.mode == "local":
            argv = ["bash", "-lc", command]
        elif not self.alias:
            return 2, "", ("No SSH host set. Enter the host you use with `ssh` "
                           "(an alias from ~/.ssh/config, or user@hostname).")
        else:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
                    self.alias, "bash -lc " + shlex.quote(command)]
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                               timeout=timeout or self.timeout)
            return p.returncode, p.stdout, p.stderr
        except FileNotFoundError:
            return 127, "", ("bash not found on PATH." if self.mode == "local"
                             else "ssh client not found on PATH.")
        except subprocess.TimeoutExpired:
            return 124, "", ("ssh timed out after %ss. This host's SSH leg is known to "
                             "wedge at connection setup for minutes at a time while the "
                             "cluster itself is fine — do NOT resubmit; check "
                             "squeue/sacct once it recovers." % (timeout or self.timeout))

    def diagnose(self):
        """Explain WHY a connection failed, from this process's point of view.

        The common trap: Jupyter running somewhere other than the shell you normally
        ssh from (WSL, a container, a remote server). Then `ssh <host>` works in your
        terminal and fails here, because this process reads a different ~/.ssh/config.
        """
        import shutil as _sh
        lines = []
        exe = _sh.which("ssh")
        # getpass.getuser() raises on systems where the usual env vars are unset and
        # the POSIX pwd module is absent (e.g. some Windows/sandboxed kernels), so
        # read the environment directly rather than letting the diagnostic itself fail.
        who = (os.environ.get("USER") or os.environ.get("USERNAME")
               or os.environ.get("LOGNAME") or "unknown")
        lines.append("ssh client      : %s" % (exe or "NOT FOUND on PATH"))
        lines.append("running as      : %s on %s" % (who, sys.platform))
        lines.append("home directory  : %s" % pathlib.Path.home())
        cfg = pathlib.Path.home() / ".ssh" / "config"
        if cfg.exists():
            txt = cfg.read_text(errors="replace")
            hosts = re.findall(r"^\s*Host\s+(.+)$", txt, re.M | re.I)
            hosts = [h for line in hosts for h in line.split()]
            lines.append("~/.ssh/config   : %d Host entries -> %s"
                         % (len(hosts), ", ".join(hosts[:12]) or "(none)"))
            if self.alias not in hosts and "@" not in self.alias and "." not in self.alias:
                lines.append("  !! %r is NOT one of them. That is why the hostname will "
                             "not resolve." % self.alias)
        else:
            lines.append("~/.ssh/config   : MISSING at %s" % cfg)
            lines.append("  !! No ssh config here, so the alias %r cannot resolve."
                         % self.alias)
        lines.append("")
        lines.append("If `ssh %s` works in your terminal but not here, this kernel is "
                     "running as a\ndifferent user or on a different machine (WSL, a "
                     "container, a remote Jupyter\nserver). Either start Jupyter from "
                     "that same shell, or enter a full user@hostname as the\nSSH host and point "
                     "IdentityFile at a key this process can read." % self.alias)
        return "\n".join(lines)

    def check(self):
        rc, out, err = self.run("hostname; id -Gn", timeout=60)
        if rc == 0:
            return True, out.strip()
        msg = (err or out).strip()
        if "could not resolve hostname" in msg.lower() or "name or service not known" in msg.lower():
            msg += "\n\n" + self.diagnose()
        elif "permission denied" in msg.lower():
            msg += ("\n\nThe host was reached but refused the key. Check that your public "
                    "key is in\n~/.ssh/authorized_keys on the cluster, and that ~/.ssh is "
                    "700 and\nauthorized_keys is 600 there — wrong permissions make sshd "
                    "ignore the file\nsilently and fall back to a password.")
        return False, msg

    def submit(self, script, workdir, jobname="job"):
        """Stage the script via base64 (quoting-safe) and sbatch it."""
        if not workdir or not (workdir.startswith("/") or workdir.startswith("~")):
            return SubmitResult(False, stderr="Working directory must be an absolute path.")
        script = script.replace("\r\n", "\n").replace("\r", "\n")      # CRLF guard
        name = re.sub(r"[^A-Za-z0-9._-]", "_", jobname) or "job"
        remote = "%s/%s.sh" % (workdir, name)
        if self.mode == "local":
            d = pathlib.Path(workdir).expanduser()
            d.mkdir(parents=True, exist_ok=True)
            f = d / (name + ".sh")
            # NOT Path.write_text(newline=...) - that keyword needs Python 3.10+, and
            # the cluster's default python3 is older. open() takes it everywhere.
            with open(str(f), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)                                    # LF, always
            rc, out, err = self.run("cd %s && sbatch %s"
                                    % (shlex.quote(str(d)), shlex.quote(str(f))), timeout=180)
            m = re.search(r"Submitted batch job (\d+)", out or "")
            return (SubmitResult(True, m.group(1), out, err, str(f)) if m
                    else SubmitResult(False, None, out, err, str(f)))
        b64 = base64.b64encode(script.encode()).decode()
        cmd = ("mkdir -p %s && printf %%s %s | base64 -d > %s && cd %s && sbatch %s"
               % (shlex.quote(workdir), shlex.quote(b64), shlex.quote(remote),
                  shlex.quote(workdir), shlex.quote(remote)))
        rc, out, err = self.run(cmd, timeout=180)
        m = re.search(r"Submitted batch job (\d+)", out or "")
        if m:
            return SubmitResult(True, m.group(1), out, err, remote)
        return SubmitResult(False, None, out, err, remote)

    def dry_run(self, script):
        """sbatch --test-only: ask Slurm whether it WOULD schedule this, without queuing."""
        b64 = base64.b64encode(script.replace("\r\n", "\n").encode()).decode()
        remote = "/tmp/.igb_dryrun_%d.sh" % os.getpid()
        cmd = ("printf %%s %s | base64 -d > %s && sbatch --test-only %s 2>&1; rm -f %s"
               % (shlex.quote(b64), remote, remote, remote))
        rc, out, err = self.run(cmd, timeout=120)
        return (out or err).strip()

    # ---- file transfer
    def home(self):
        """The cluster-side $HOME (used to expand a leading ~ in remote paths)."""
        if self.mode == "local":
            return str(pathlib.Path.home())
        rc, out, err = self.run("echo $HOME", timeout=60)
        return out.strip() if rc == 0 and out.strip() else None

    def expand(self, path):
        if path.startswith("~"):
            h = self.home()
            if h:
                return h + path[1:]
        return path

    def put(self, local, remote):
        """Copy a local file to an absolute (or ~) path on the cluster. Returns (ok, msg)."""
        remote = self.expand(remote)
        if self.mode == "local":
            import shutil
            try:
                pathlib.Path(remote).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(local), remote)
                return True, remote
            except OSError as e:
                return False, str(e)
        rc, out, err = self.run("mkdir -p %s" % shlex.quote(os.path.dirname(remote)), timeout=60)
        if rc != 0:
            return False, (err or out).strip()
        return self._scp([str(local), "%s:%s" % (self.alias, remote)], remote)

    def get(self, remote, local):
        """Copy a file from the cluster to a local path. Returns (ok, msg)."""
        remote = self.expand(remote)
        pathlib.Path(local).parent.mkdir(parents=True, exist_ok=True)
        if self.mode == "local":
            import shutil
            try:
                shutil.copyfile(remote, str(local))
                return True, str(local)
            except OSError as e:
                return False, str(e)
        return self._scp(["%s:%s" % (self.alias, remote), str(local)], str(local))

    def _scp(self, args, dest):
        argv = ["scp", "-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"] + args
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=600)
        except FileNotFoundError:
            return False, "scp not found on PATH."
        except subprocess.TimeoutExpired:
            return False, "scp timed out after 600 s."
        return (p.returncode == 0), (dest if p.returncode == 0 else (p.stderr or p.stdout).strip())

    def listdir(self, remote):
        """File names in a cluster directory ([] if it does not exist)."""
        remote = self.expand(remote)
        if self.mode == "local":
            try:
                return sorted(os.listdir(remote))
            except OSError:
                return []
        rc, out, _e = self.run("ls -1 %s 2>/dev/null" % shlex.quote(remote), timeout=60)
        return [l for l in out.splitlines() if l.strip()]

    def listfiles(self, remote):
        """Paths of every file under a cluster directory, relative to it (subfolders too)."""
        remote = self.expand(remote)
        if self.mode == "local":
            out = []
            for base, _dirs, names in os.walk(remote):
                for n in names:
                    out.append(os.path.relpath(os.path.join(base, n), remote))
            return sorted(out)
        rc, out, _e = self.run("cd %s 2>/dev/null && find . -type f | sed 's#^\\./##'"
                               % shlex.quote(remote), timeout=120)
        return sorted(l for l in out.splitlines() if l.strip())

    def job_state(self, job_id):
        """Slurm state of a job (PENDING, RUNNING, COMPLETED, FAILED, ...) or ''."""
        rc, out, _e = self.run("sacct -j %s -X -n -P -o State 2>/dev/null | head -1; "
                               "squeue -h -j %s -o %%T 2>/dev/null"
                               % (shlex.quote(str(job_id)), shlex.quote(str(job_id))), timeout=60)
        states = [s.strip().split()[0] for s in out.splitlines() if s.strip()]
        return states[-1] if states else ""

    # ---- modules
    def list_modules(self, cache_hours=24, refresh=False):
        """Return (sorted module names, note) from `module -t avail` on the cluster.

        Cached per alias in ~/.cache/igb_slurm/ so reopening the notebook is instant;
        refresh=True forces a fresh query. On failure returns ([], reason).
        """
        import time
        cache = (pathlib.Path.home() / ".cache" / "igb_slurm"
                 / ("modules_%s.txt" % re.sub(r"[^A-Za-z0-9._-]", "_",
                                              self.alias if self.mode == "ssh" else "local")))
        if not refresh:
            try:
                age_h = (time.time() - cache.stat().st_mtime) / 3600
                if age_h < cache_hours:
                    names = [l for l in cache.read_text().splitlines() if l.strip()]
                    if names:
                        return names, "%d modules (cached %.0f h ago)" % (len(names), age_h)
            except OSError:
                pass
        # Lmod and Tcl modules both write `avail` to stderr; merge it into stdout.
        rc, out, err = self.run("module -t avail 2>&1", timeout=180)
        names = parse_module_avail(out)
        if not names:
            msg = (out + err).strip().splitlines()
            return [], ("could not list modules (rc=%s): %s"
                        % (rc, msg[-1] if msg else "no output"))
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with open(str(cache), "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(names) + "\n")
        except OSError:
            pass
        return names, "%d modules (fresh from the cluster)" % len(names)

    # ---- monitoring
    def squeue(self):
        return self.run('squeue -u "$USER" -o "%.10i %.12j %.9P %.8T %.10M %.6D %R"')[1]

    def sacct(self, since="today"):
        return self.run('sacct -u "$USER" -S %s -X --format=JobID,JobName%%18,Partition,'
                        'AllocCPUS,ReqTRES%%28,Elapsed,State,End' % shlex.quote(since))[1]

    def seff(self, job_id):
        return self.run("seff %s" % shlex.quote(str(job_id)))[1]

    def why_pending(self, job_id):
        return self.run("scontrol show job %s | grep -E 'JobState|Reason|TRES|StartTime'"
                        % shlex.quote(str(job_id)))[1]

    def tail(self, path, n=60):
        return self.run("tail -n %d %s" % (int(n), shlex.quote(path)))[1]

    def cancel(self, job_id):
        rc, out, err = self.run("scancel %s" % shlex.quote(str(job_id)))
        return (out + err).strip() or ("scancel %s sent." % job_id)
