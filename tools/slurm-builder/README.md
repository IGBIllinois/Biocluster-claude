# Slurm job builder — notebook GUI

Build, validate and submit Slurm jobs on **IGB Biocluster 4** from a Jupyter notebook.

The point is not saving keystrokes. It is that the generated script is **correct by
construction for this cluster**: the tool only offers partitions you can actually submit
to, refuses a memory request that would pend forever with no error, always sets a wall
limit, guards `TMPDIR`, writes LF endings, and blocks the specific mistakes that have
cost people runs here.

## Setup

The notebook works in two places and **detects which automatically** — the setup cell
prints the mode it chose.

### Option A — on the cluster (recommended, nothing to install)

IGB runs JupyterHub at **<https://bioapps3.igb.illinois.edu/jupyter>**. Log in with your
IGB credentials, navigate to this folder in your home directory, and open
`SlurmBuilder.ipynb`. Because it is already on the cluster, it calls `sbatch` directly —
**no SSH, no tunnel, no port forwarding.**

If you would rather run your own server from a shell on the cluster:

```
module purge
module load jupyterlab/4.6.4-IGB-gcc-15.2.0-Python-3.14.0   # ships ipywidgets 8.1.9
jupyter lab --no-browser --port 8888
```

then forward the port from your laptop with `ssh -N -L 8888:localhost:8888 igb`.

> **If the notebook is on a login node** (`biologin-*`), use it to **build and submit**
> jobs only. Running analysis there is compute on a login node — against IGB policy, and
> accounts can be locked. Let the submitted jobs do the work. To be safe, start Jupyter
> inside an interactive job instead; the tool works there too.

### Option B — from your own machine

```
pip install -r requirements.txt
jupyter notebook SlurmBuilder.ipynb
```

**Prerequisite: `ssh igb` must already work in a terminal.** The notebook shells out to
your own ssh client and inherits your `~/.ssh/config`, keys and agent. It never asks for,
stores or transmits a password, and pulls in no SSH library. If you use a different alias,
change `SSH_ALIAS` in the first cell.

A `~/.ssh/config` entry looks like:

```
Host igb
    HostName biologin-0.igb.illinois.edu
    User <your-igb-username>
    IdentityFile ~/.ssh/id_ed25519
```

If the connection fails, the setup cell prints a diagnosis — which `ssh` it found, which
user and home directory the kernel is running as, and whether your alias is in that
process's `~/.ssh/config`. The usual cause is Jupyter running as a different user or on a
different machine from the shell you normally `ssh` from.

## Using it

1. **Setup cell** — prints the partition table and tests the connection.
2. **Build and submit** — fill the fields; the script regenerates as you type.
   - **Validate** — check against the cluster's limits and the known failure modes.
   - **Dry run** — `sbatch --test-only`; asks Slurm whether it *would* schedule the job,
     and when, without queuing anything. Use this before a long job.
   - **Submit** — refuses while any error is outstanding.
3. **Monitor** — queue, today's history, why a job is pending, `seff` efficiency after
   it finishes, tail the log, cancel.

Jobs land in `REMOTE_BASE/<jobname>/` (default `~/slurm_jobs/`) with the script, a
`run.log`, and whatever the job writes.

## What it refuses, and why

Each of these is a failure already paid for on this cluster — see
`skills/igb-cluster/references/failures.md`.

| Blocked | Why |
|---|---|
| Any partition but `normal` / `gpu` | The rest appear in `sinfo -a` but reject your jobs. An idle node you cannot submit to is not capacity. |
| `--mem` over the node ceiling | Does **not** error at submit. The job pends forever with `Reason=Resources` and no message — the one silent failure here. |
| Missing or unparseable wall time | Both partitions report `DefaultTime=NONE` and `MaxTime=UNLIMITED`, so a job without `-t` runs until it finishes, fails, or is cancelled. |
| GPUs on `normal`, or more GPUs/CPUs than a node has | Unschedulable. |
| `pip install` / `conda create` / `venv` / container build in the body | Compute nodes have **no internet**. Build on the login node, load in the job. |
| Piped `module load` (`\| head`, `$(...)`) | Runs in a subshell and silently discards the load; you fall through to the system python with an error that points nowhere near the cause. |

Warnings (which do not block): requesting every GPU on a node, a download in the body,
a wall limit over 14 days, carriage returns in the body.

## Where the numbers come from

`igb_slurm.py` imports `IGB_PARTITIONS` from `skills/igb-cluster/kernel.py`, so the tool
and the skills cannot drift apart — update the hardware in one place and both follow.
`PARTITION_SOURCE` tells you at runtime which it used; if the skills tree is missing it
falls back to a built-in copy and says so.

## Without the GUI

`igb_slurm.py` is standard-library only and importable on its own — useful for sweeps:

```python
import igb_slurm as S

for mem in (16, 32, 64):
    script = S.build_script(jobname=f"sweep{mem}", partition="normal",
                            cpus=8, mem_gb=mem, walltime="02:00:00",
                            modules=["SAMtools/1.22-IGB-gcc-15.2.0"],
                            body="samtools sort -@ 8 in.bam -o out.bam")
    print(S.Cluster("igb").submit(script, f"/home/n-z/<user>/jobs/sweep{mem}",
                                  f"sweep{mem}").job_id)
```

## One caution

If a submit reports a transport error, **check before resubmitting**:

```
sacct -u $USER -S today -X | grep <jobname>
```

On this host a dead connection can follow a *successful* `sbatch`. Resubmitting
double-books the GPU and forfeits your queue position. The notebook prints this warning
on any failed submit.
