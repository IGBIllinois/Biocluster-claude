"""Connection panel shared by the notebook tools.

On the cluster (JupyterHub or a login node) it connects directly and shows only a
status bar. Anywhere else it shows a collapsed "connect over SSH" section where the user
enters their own SSH host; no host is built in. The last host a user connected with is
remembered in their own ~/.cache/igb_slurm/ssh_host.txt.
"""

from __future__ import annotations

import os
import pathlib

import ipywidgets as W
from IPython.display import clear_output

import igb_slurm as S

HUB_URL = "https://bioapps3.igb.illinois.edu/jupyter"
CACHE_DIR = pathlib.Path.home() / ".cache" / "igb_slurm"
_HOST_FILE = CACHE_DIR / "ssh_host.txt"


def _remembered_host():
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


def status_text(cl):
    """Partition table, connection mode and result, login-node warning."""
    lines = []
    for name, p in sorted(S.PARTITIONS.items()):
        gpu = ", %dx %s" % (p["gpus_per_node"], p["gpu_type"]) if p["gpus_per_node"] else ""
        lines.append("  %-7s %4d CPU/node   %5d GB ceiling%s"
                     % (name, p["cpus_per_node"], p["mem_ceiling_mb"] // 1000, gpu))
    lines.append("\nmode: %s" % cl.where)
    ok, info = cl.check()
    if ok:
        host = info.splitlines()[0]
        lines.append("connection: OK -> %s" % host)
        if cl.mode == "local" and host.startswith("biologin"):
            lines.append("\nNOTE: this is a LOGIN node. This tool only builds and submits jobs;\n"
                         "      the heavy work runs in the submitted job, as IGB policy requires.")
    else:
        lines.append("connection: FAILED\n")
        lines.append(info)
    return ok, "\n".join(lines)


class ConnectionPanel(object):
    """`panel.cl` is the current Cluster, `panel.ok` whether it answered.

    Call `panel.start()` once the UI is displayed. Functions in `panel.on_connect` run
    after every successful connection (e.g. to load a module list).
    """

    def __init__(self):
        self.cl = S.Cluster()                  # auto: direct on the cluster, else ssh
        self.ok = False
        self.on_cluster = self.cl.mode == "local"
        self.on_connect = []

        self._out = W.Output()
        self._status = W.Accordion(children=[self._out])

        self._host = W.Text(value=_remembered_host(), placeholder="ssh alias or netid@hostname",
                            description="SSH host", layout=W.Layout(width="420px"),
                            style={"description_width": "80px"})
        self._go = W.Button(description="Connect", icon="plug", button_style="info")
        self._go.on_click(self.connect)
        note = W.HTML("<small>Uses your own ssh client, ~/.ssh/config and keys; "
                      "`ssh &lt;host&gt;` must already work in a terminal without a password "
                      "prompt. Only the host name is remembered.</small>")
        self._ssh = W.Accordion(children=[W.VBox([W.HBox([self._host, self._go]), note])])
        self._ssh.set_title(0, "Connect from this computer (SSH) - advanced")
        self._ssh.selected_index = None
        self._ssh.layout.display = "none" if self.on_cluster else None

        self.widget = W.VBox([self._status, self._ssh])

    def refresh(self):
        cl = self.cl
        with self._out:
            clear_output()
            if cl.mode == "ssh" and not cl.alias:
                self.ok = False
                print("This notebook is not running on the cluster.\n\n"
                      "Open it on the IGB JupyterHub instead:\n  %s\n\n"
                      "(Advanced: to work from this computer over SSH, use the\n"
                      " 'Connect from this computer' section below.)" % HUB_URL)
                self._status.set_title(0, "Status: not on the cluster - open this on the "
                                          "IGB JupyterHub")
                self._status.selected_index = 0
                return
            self.ok, txt = status_text(cl)
            print(txt)
        self._status.set_title(0, "Status: %s - %s"
                               % ("connected" if self.ok else "CONNECTION FAILED", cl.where))
        self._status.selected_index = None if self.ok else 0
        if self.ok:
            for fn in self.on_connect:
                fn()

    def connect(self, _=None):
        host = self._host.value.strip()
        if not host:
            return
        self._go.disabled, self._go.description = True, "Connecting..."
        try:
            self.cl = S.Cluster(host, mode="ssh")
            self.refresh()
            if self.ok:
                _remember_host(host)
                self._ssh.selected_index = None
        finally:
            self._go.disabled, self._go.description = False, "Connect"

    def start(self):
        if not self.on_cluster and self._host.value.strip():
            self.connect()               # this user connected before: reconnect quietly
        else:
            self.refresh()
