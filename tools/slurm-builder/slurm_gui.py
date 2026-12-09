"""SlurmBuilder GUI: the widget layer over igb_slurm.py, in one call.

The notebook holds a single cell:

    from slurm_gui import launch; launch()

All GUI code lives here, so users see a UI rather than code. Everything this file used to
print from the notebook's setup cell (partition table, connection mode, login-node
warning) now shows in the "Status" panel at the top of the UI.
"""

from __future__ import annotations

import os
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import igb_slurm as S                              # noqa: E402
import ipywidgets as W                             # noqa: E402
from IPython.display import display, clear_output  # noqa: E402

__all__ = ["launch"]


def _status_text(cl):
    """What the old setup cell printed, as one string."""
    lines = ["tool directory: %s" % _HERE]
    for name, p in sorted(S.PARTITIONS.items()):
        gpu = ", %dx %s" % (p["gpus_per_node"], p["gpu_type"]) if p["gpus_per_node"] else ""
        lines.append("  %-7s %4d CPU/node   %5d GB ceiling%s"
                     % (name, p["cpus_per_node"], p["mem_ceiling_mb"] // 1000, gpu))
    if S.PARTITION_SOURCE.startswith("built-in"):
        lines.append("\nNOTE: partition numbers are a built-in copy (skills/igb-cluster/kernel.py\n"
                     "      not found next to this folder). Correct, but not linked to the skills.")
    else:
        lines.append("\npartition facts linked to: %s" % S.PARTITION_SOURCE)
    lines.append("\nmode: %s" % cl.where)

    ok, info = cl.check()
    if ok:
        host = info.splitlines()[0]
        lines.append("connection: OK -> %s" % host)
        if cl.mode == "local" and host.startswith("biologin"):
            lines.append(
                "\nNOTE: this is a LOGIN node. Use this tool to BUILD AND SUBMIT jobs.\n"
                "      Do not run analysis here - compute on a login node is against IGB\n"
                "      policy and can get an account locked. Let the submitted jobs do the work.")
    else:
        lines.append("connection: FAILED\n")
        lines.append(info)
    return ok, "\n".join(lines)


HUB_URL = "https://bioapps3.igb.illinois.edu/jupyter"
_HOST_FILE = pathlib.Path.home() / ".cache" / "igb_slurm" / "ssh_host.txt"


def _remembered_host():
    """Host for off-cluster use: $SLURM_SSH_HOST, else what this user last connected to."""
    env = os.environ.get("SLURM_SSH_HOST", "").strip()
    if env:
        return env
    try:
        return _HOST_FILE.read_text().strip()
    except OSError:
        return ""


def _remember_host(host):
    try:
        _HOST_FILE.parent.mkdir(parents=True, exist_ok=True)
        _HOST_FILE.write_text(host + "\n")
    except OSError:
        pass


def launch(remote_base="~/slurm_jobs"):
    """Build and display the whole SlurmBuilder UI.

    On the cluster (JupyterHub or a login node) it talks to Slurm directly - nothing to
    configure. Anywhere else it shows a collapsed "connect over SSH" section where the
    user enters their own SSH host; no host is built in.

    remote_base : jobs land in remote_base/<jobname>/ on the cluster.
    """
    try:                                   # so igb_slurm's cwd search also finds skills/
        os.chdir(str(_HERE))
    except OSError:
        pass

    C = {"cl": S.Cluster(), "ok": False}   # auto: direct on the cluster, else ssh (no host yet)
    on_cluster = C["cl"].mode == "local"
    last = {"job_id": None, "workdir": None}

    # ------------------------------------------------------------------ status
    st_out = W.Output()
    st_box = W.Accordion(children=[st_out])

    def _refresh_status():
        cl = C["cl"]
        with st_out:
            clear_output()
            if cl.mode == "ssh" and not cl.alias:
                C["ok"] = False
                print("This notebook is not running on the cluster.\n\n"
                      "Open it on the IGB JupyterHub instead:\n  %s\n\n"
                      "(Advanced: to submit from this computer over SSH, use the\n"
                      " 'Connect from this computer' section below.)" % HUB_URL)
                st_box.set_title(0, "Status: not on the cluster - open this on the IGB JupyterHub")
                st_box.selected_index = 0
                return
            C["ok"], status = _status_text(cl)
            print(status)
        st_box.set_title(0, "Status: %s - %s"
                         % ("connected" if C["ok"] else "CONNECTION FAILED", cl.where))
        st_box.selected_index = None if C["ok"] else 0   # open only when something is wrong

    # ------------------------------------------- off-cluster ssh (hidden by default)
    s_host = W.Text(value=_remembered_host(), placeholder="ssh alias or netid@hostname",
                    description="SSH host", layout=W.Layout(width="420px"),
                    style={"description_width": "80px"})
    s_go = W.Button(description="Connect", icon="plug", button_style="info")
    s_msg = W.HTML("<small>Uses your own ssh client, ~/.ssh/config and keys; "
                   "`ssh &lt;host&gt;` must already work in a terminal without a password "
                   "prompt. Nothing is stored except the host name, so it is filled in next "
                   "time.</small>")
    ssh_box = W.Accordion(children=[W.VBox([W.HBox([s_host, s_go]), s_msg])])
    ssh_box.set_title(0, "Connect from this computer (SSH) - advanced")
    ssh_box.selected_index = None
    ssh_box.layout.display = "none" if on_cluster else None

    def _connect(_=None):
        host = s_host.value.strip()
        if not host:
            return
        s_go.disabled, s_go.description = True, "Connecting..."
        try:
            C["cl"] = S.Cluster(host, mode="ssh")
            _refresh_status()
            if C["ok"]:
                _remember_host(host)
                ssh_box.selected_index = None
            _load()
        finally:
            s_go.disabled, s_go.description = False, "Connect"

    s_go.on_click(_connect)

    # ---------------------------------------------------------- build & submit
    LAY = W.Layout(width="420px")
    STYLE = {"description_width": "110px"}

    w_name = W.Text(value="myjob", description="Job name", layout=LAY, style=STYLE)
    w_part = W.Dropdown(options=sorted(S.PARTITIONS), value="normal",
                        description="Partition", layout=LAY, style=STYLE)
    w_nodes = W.BoundedIntText(value=1, min=1, max=7, description="Nodes", layout=LAY, style=STYLE)
    w_cpus = W.BoundedIntText(value=8, min=1, max=128, description="CPUs (-n)", layout=LAY, style=STYLE)
    w_mem = W.BoundedIntText(value=16, min=1, max=2000, description="Memory (GB)", layout=LAY, style=STYLE)
    w_gpus = W.BoundedIntText(value=0, min=0, max=0, description="GPUs", layout=LAY, style=STYLE)
    w_time = W.Text(value="04:00:00", description="Wall time", layout=LAY, style=STYLE)
    w_mail = W.Text(value="", placeholder="optional", description="Email", layout=LAY, style=STYLE)
    w_dir = W.Text(value=remote_base, description="Remote dir", layout=LAY, style=STYLE)
    w_mods = W.Textarea(value="", placeholder="pick from the list above, or type one per line",
                        description="Selected", layout=W.Layout(width="420px", height="90px"), style=STYLE)

    # --------------------------------------------------- module picker
    MAX_SHOWN = 500
    mods = {"all": [], "note": ""}
    p_search = W.Text(placeholder="search modules, e.g. samtools gcc",
                      layout=W.Layout(width="320px"), continuous_update=True)
    p_refresh = W.Button(description="Refresh", icon="refresh", layout=W.Layout(width="95px"),
                         tooltip="Ask the cluster again (otherwise cached for 24 h)")
    p_list = W.Select(options=[], rows=9, layout=W.Layout(width="420px"))
    p_add = W.Button(description="Add", icon="plus", button_style="info",
                     layout=W.Layout(width="100px"))
    p_clear = W.Button(description="Clear selected", icon="times", layout=W.Layout(width="140px"))
    p_note = W.HTML()

    def _filter(*_):
        terms = p_search.value.lower().split()
        hits = [m for m in mods["all"] if all(t in m.lower() for t in terms)]
        p_list.options = hits[:MAX_SHOWN]
        if mods["all"]:
            extra = (" - showing first %d, narrow the search" % MAX_SHOWN
                     if len(hits) > MAX_SHOWN else "")
            p_note.value = "<small>%s. %d of %d match%s</small>" % (
                mods["note"], len(hits), len(mods["all"]), extra)

    def _load(refresh=False):
        if not C["ok"]:
            p_note.value = "<small>Not connected - type module names by hand.</small>"
            return
        p_note.value = "<small>Asking the cluster for its module list...</small>"
        names, note = C["cl"].list_modules(refresh=refresh)
        mods["all"], mods["note"] = names, note
        _filter()
        if not names:
            p_note.value = "<small>%s - type module names by hand.</small>" % note

    def _add(_=None):
        m = p_list.value
        if not m:
            return
        cur = [l.strip() for l in w_mods.value.splitlines() if l.strip()]
        if m not in cur:
            # One version per tool: replace an older pick of the same name.
            base = m.split("/")[0]
            cur = [c for c in cur if c.split("/")[0] != base] + [m]
            w_mods.value = "\n".join(cur)

    p_search.observe(_filter, "value")
    p_refresh.on_click(lambda _: _load(refresh=True))
    p_add.on_click(_add)
    p_clear.on_click(lambda _: setattr(w_mods, "value", ""))

    module_box = W.VBox([
        W.HTML("<b>Modules</b>"),
        W.HBox([p_search, p_refresh]),
        p_list,
        W.HBox([p_add, p_clear]),
        w_mods,
        p_note,
    ])
    w_venv = W.Text(value="", placeholder="optional, e.g. ~/models/venv",
                    description="venv", layout=LAY, style=STYLE)
    w_body = W.Textarea(value="echo hello from $(hostname)",
                        description="Commands", layout=W.Layout(width="860px", height="160px"), style=STYLE)
    w_prev = W.Textarea(value="", layout=W.Layout(width="860px", height="420px"), disabled=True)
    out = W.Output()

    def _args():
        return dict(jobname=w_name.value.strip() or "job", partition=w_part.value,
                    nodes=w_nodes.value, cpus=w_cpus.value, mem_gb=w_mem.value,
                    gpus=w_gpus.value, walltime=w_time.value.strip(),
                    modules=w_mods.value.splitlines(), venv=w_venv.value,
                    body=w_body.value, email=w_mail.value)

    def _preview(*_):
        w_prev.value = S.build_script(**_args())

    def _limits(*_):
        p = S.PARTITIONS[w_part.value]
        w_cpus.max = p["cpus_per_node"]
        w_mem.max = p["mem_ceiling_mb"] // 1000
        w_gpus.max = p["gpus_per_node"]
        if p["gpus_per_node"] == 0:
            w_gpus.value, w_gpus.disabled = 0, True
        else:
            w_gpus.disabled = False
            if w_gpus.value == 0:
                w_gpus.value = 1
        w_cpus.value = min(w_cpus.value, w_cpus.max)
        w_mem.value = min(w_mem.value, w_mem.max)
        _preview()

    def _validate():
        a = _args()
        errs, warns = S.validate(a["partition"], a["cpus"], a["mem_gb"], a["gpus"],
                                 a["walltime"], a["body"], a["nodes"])
        if mods["all"]:
            known = set(mods["all"])
            for m in [m.strip() for m in a["modules"] if m.strip()]:
                if m not in known:
                    warns.append("Module %r is not in the cluster's list. `module load` of a "
                                 "wrong name fails inside the job; pick it from the list." % m)
        return errs, warns

    def _report(errs, warns):
        for e in errs:
            print("ERROR  ", e)
        for w in warns:
            print("warning", w)
        if not errs and not warns:
            print("No problems found.")

    def on_validate(_):
        with out:
            clear_output()
            _report(*_validate())

    def on_dry(_):
        with out:
            clear_output()
            errs, warns = _validate()
            _report(errs, warns)
            if errs:
                print("\nFix the errors above first.")
                return
            print("\nAsking Slurm whether it would schedule this (nothing is queued)...")
            print(C["cl"].dry_run(S.build_script(**_args())))

    def on_submit(_):
        with out:
            clear_output()
            errs, warns = _validate()
            _report(errs, warns)
            if errs:
                print("\nRefusing to submit while there are errors.")
                return
            a = _args()
            wd = w_dir.value.strip().rstrip("/") + "/" + a["jobname"]
            if wd.startswith("~"):
                _rc, home, _e = C["cl"].run("echo $HOME")
                wd = home.strip() + wd[1:]
            print("\nsubmitting to", wd)
            res = C["cl"].submit(S.build_script(**a), wd, a["jobname"])
            if res.ok:
                last["job_id"], last["workdir"] = res.job_id, wd
                m_job.value = res.job_id            # Monitor tab follows the new job
                print("submitted. job id:", res.job_id)
                print("log:", wd + "/run.log")
                print("\nSee the Monitor tab, or on the cluster:")
                print("  squeue -u $USER ; tail -f " + wd + "/run.log")
            else:
                print("SUBMIT FAILED")
                print((res.stdout + res.stderr).strip()[:900])
                print("\nIMPORTANT: a transport error can follow a SUCCESSFUL sbatch on this "
                      "host.\nCheck `sacct -u $USER -S today -X` before resubmitting - "
                      "resubmitting\ndouble-books the GPU and forfeits your queue position.")

    w_part.observe(_limits, "value")
    for wdg in (w_name, w_nodes, w_cpus, w_mem, w_gpus, w_time, w_mail, w_mods, w_venv, w_body):
        wdg.observe(_preview, "value")

    b_val = W.Button(description="Validate", icon="check")
    b_dry = W.Button(description="Dry run", icon="flask")
    b_sub = W.Button(description="Submit", button_style="primary", icon="paper-plane")
    b_val.on_click(on_validate)
    b_dry.on_click(on_dry)
    b_sub.on_click(on_submit)

    build_tab = W.VBox([
        W.HBox([W.VBox([w_name, w_part, w_nodes, w_cpus, w_mem, w_gpus, w_time, w_mail, w_dir]),
                W.VBox([module_box, w_venv])]),
        w_body,
        W.HBox([b_val, b_dry, b_sub]),
        W.HTML("<b>Generated script</b> (read-only - edit the fields above)"),
        w_prev, out,
    ])

    # ----------------------------------------------------------------- monitor
    m_job = W.Text(value="", description="Job id",
                   layout=W.Layout(width="320px"), style={"description_width": "80px"})
    m_out = W.Output()

    def _show(txt):
        with m_out:
            clear_output()
            print((txt or "").rstrip() or "(no output)")

    def _mk(label, fn, style=""):
        b = W.Button(description=label, button_style=style)
        b.on_click(lambda _: _show(fn()))
        return b

    def _tail():
        wd = last["workdir"]
        return C["cl"].tail(wd + "/run.log") if wd else "No job submitted from this session yet."

    monitor_tab = W.VBox([
        W.HTML("Works on the job just submitted, or type any job id."),
        W.HBox([m_job]),
        W.HBox([_mk("My queue", lambda: C["cl"].squeue()),
                _mk("Today (sacct)", lambda: C["cl"].sacct("today")),
                _mk("Why pending?", lambda: C["cl"].why_pending(m_job.value.strip())),
                _mk("Efficiency (seff)", lambda: C["cl"].seff(m_job.value.strip())),
                _mk("Tail run.log", _tail),
                _mk("Cancel", lambda: C["cl"].cancel(m_job.value.strip()), "danger")]),
        m_out,
    ])

    # -------------------------------------------------------------------- page
    tabs = W.Tab(children=[build_tab, monitor_tab])
    tabs.set_title(0, "1 · Build and submit")
    tabs.set_title(1, "2 · Monitor")

    _limits()
    _preview()
    ui = W.VBox([W.HTML("<h2>IGB Slurm Job Builder</h2>"), st_box, ssh_box, tabs])
    display(ui)
    if not on_cluster and s_host.value.strip():
        _connect()                    # this user connected before: reconnect quietly
    else:
        _refresh_status()
        _load()
    return None          # nothing echoed under the UI
