"""Evo 2 Embeddings: upload a FASTA, run Evo 2 on a Biocluster GPU, get embeddings back.

The notebook holds a single cell:

    from evo2_gui import launch; launch()

Pieces:
    evo2_embed.py     the worker that runs inside the GPU job (also usable on its own)
    igb_slurm.py      script building, validation, submission and file transfer
    cluster_panel.py  connection status (direct on the cluster, optional SSH elsewhere)
"""

from __future__ import annotations

import base64
import html
import json
import os
import pathlib
import re
import statistics
import sys
import tempfile
import threading
import time

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import ipywidgets as W                              # noqa: E402
from IPython.display import display, clear_output   # noqa: E402

import igb_slurm as S                               # noqa: E402
import evo2_embed as E                              # noqa: E402
from cluster_panel import ConnectionPanel, CACHE_DIR  # noqa: E402

__all__ = ["launch"]

WORKER = _HERE / "evo2_embed.py"
RESULTS_DIR = _HERE / "results"
SETTINGS_FILE = CACHE_DIR / "evo2_settings.json"
HISTORY_FILE = CACHE_DIR / "evo2_jobs.json"
EVO2_DIM_7B = 4096                       # hidden size of the 7B models (size estimates)
DOWNLOAD_LIMIT_MB = 25                   # bigger files are listed by path, not embedded


# ----------------------------------------------------------------------- persistence
def _load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1))
    except OSError:
        pass


# ---------------------------------------------------------------------------- helpers
def _uploaded_files(upload):
    """(name, bytes) pairs from a FileUpload, for ipywidgets 7 and 8."""
    v = upload.value
    if isinstance(v, dict):                                   # ipywidgets 7
        return [(n, bytes(d["content"])) for n, d in v.items()]
    return [(d["name"], bytes(d["content"])) for d in v]      # ipywidgets 8


def _table(rows, cols, max_rows=200):
    head = "".join("<th style='text-align:left;padding:2px 10px'>%s</th>" % html.escape(c)
                   for c in cols)
    body = []
    for r in rows[:max_rows]:
        style = " style='color:#b00'" if r.get("status") not in (None, "ok") else ""
        body.append("<tr%s>%s</tr>" % (style, "".join(
            "<td style='padding:2px 10px'>%s</td>" % html.escape(str(r.get(c, ""))) for c in cols)))
    more = ("<div><small>... %d more rows not shown</small></div>" % (len(rows) - max_rows)
            if len(rows) > max_rows else "")
    return ("<div style='max-height:320px;overflow:auto'><table style='border-collapse:"
            "collapse;font-size:12px'><tr>%s</tr>%s</table></div>%s"
            % (head, "".join(body), more))


def _download_link(path):
    size = path.stat().st_size
    if size > DOWNLOAD_LIMIT_MB * 1e6:
        return "%s (%.0f MB - too large to embed; it is in %s)" % (
            html.escape(path.name), size / 1e6, html.escape(str(path.parent)))
    b64 = base64.b64encode(path.read_bytes()).decode()
    return ("<a download='%s' href='data:application/octet-stream;base64,%s'>%s</a> "
            "<small>(%.1f KB)</small>" % (html.escape(path.name), b64,
                                          html.escape(path.name), size / 1e3))


# ----------------------------------------------------------------- auto-detection
def detect_command(root):
    """Shell command (run on the login node; file listing only, no compute) that reports
    Python environments with evo2 installed and Evo 2 weights in and around `root`.

    Searches `root` and its parent folder (so ~/models/evo2 also finds ~/models/venv),
    plus the default Hugging Face cache. Output lines are KEY=value.
    """
    import shlex
    q = shlex.quote(root)
    return r"""
root=%s; case "$root" in "~"*) root="$HOME${root#\~}";; esac
up=$(dirname "$root")
[ -d "$root" ] && echo "ROOT=$root" || echo "MISSING=$root"
# python environments: venv (bin/activate) and conda (conda-meta)
find "$root" "$up" -maxdepth 4 -path '*/bin/activate' 2>/dev/null | sed 's#/bin/activate$##; s#^#VENV=#'
find "$root" "$up" -maxdepth 4 -type d -name conda-meta 2>/dev/null | sed 's#/conda-meta$##; s#^#CONDA=#'
# where the evo2 package is installed (regular, dist-info or editable install)
find "$root" "$up" -maxdepth 8 \( -path '*site-packages/evo2' -o -path '*site-packages/evo2-*' \
     -o -path '*site-packages/__editable__*evo2*' \) 2>/dev/null | sed 's#^#PKG=#'
# containers, and whether each venv's own python exists outside a container
find "$root" "$up" -maxdepth 2 -name '*.sif' 2>/dev/null | sed 's#^#SIF=#'
find "$root" "$up" -maxdepth 4 -path '*/bin/activate' 2>/dev/null | sed 's#/bin/activate$##' |
while read -r v; do
  sys=$(sed -n 's/^include-system-site-packages *= *//p' "$v/pyvenv.cfg" 2>/dev/null)
  [ -e "$v/bin/python" ] && h=hostok || h=hostmissing
  echo "VENVCFG=$v|$h|$sys"
done
if command -v apptainer >/dev/null 2>&1; then echo "APPTAINER=apptainer"
elif command -v singularity >/dev/null 2>&1; then echo "APPTAINER=singularity"; fi
(module -t avail 2>&1 | grep -i -E '^(apptainer|singularity)[/ ]' | sed 's#(.*$##; s#^#APPMOD=#') 2>/dev/null
# weights: plain .pt files, and Hugging Face caches (snapshots are symlinks, hence -L)
find "$root" "$up" -maxdepth 5 -name '*.pt' -size +100M 2>/dev/null | sed 's#^#PT=#'
for d in "$root" "$up" "$HOME/.cache/huggingface"; do
  find "$d" -maxdepth 4 -type d -name 'models--arcinstitute--evo2*' 2>/dev/null |
  grep -v '/\.locks/' | while read -r m; do
    echo "HFMODEL=$m"
    for f in $(find -L "$m/snapshots" -maxdepth 2 -name '*.pt' 2>/dev/null); do
      echo "PT=$f"; done
  done
done
""" % q


def parse_detect(text):
    """Turn detect_command output into a suggestion dict (or explain what is missing)."""
    keys = {}
    for line in (text or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and k in ("ROOT", "MISSING", "VENV", "CONDA", "PKG", "PT", "SIF", "VENVCFG",
                         "APPTAINER", "APPMOD", "HFMODEL"):
            keys.setdefault(k, [])
            if v not in keys[k]:
                keys[k].append(v)
    envs = [("venv", p) for p in keys.get("VENV", [])] + \
           [("conda", p) for p in keys.get("CONDA", [])]
    pkgs = keys.get("PKG", [])

    def has_evo2(path):
        return any(p.startswith(path.rstrip("/") + "/") for p in pkgs)

    with_evo2 = [e for e in envs if has_evo2(e[1])]
    env = (with_evo2 or envs or [None])[0]
    pts = [p for p in keys.get("PT", []) if os.path.basename(p).startswith("evo2")] or \
        keys.get("PT", [])
    # prefer a checkpoint this GPU can run (7B), then any
    pts.sort(key=lambda p: (0 if "7b" in os.path.basename(p) else 1, p))
    pt = pts[0] if pts else None
    model = None
    if pt:
        stem = os.path.basename(pt)[:-3]
        model = stem if stem in E.MODELS else None

    # Hugging Face cache: HF_HOME is the folder that holds hub/
    hf_home = pt.split("/hub/models--")[0] if pt and "/hub/models--" in pt else ""
    hf_models = [m for m in keys.get("HFMODEL", []) if "/hub/models--" in m]
    if not pt and hf_models:             # weights cached in another layout: point HF_HOME at it
        hf_models.sort(key=lambda m: (0 if m.endswith("evo2_7b") else 1, m))
        hf_home = hf_models[0].split("/hub/models--")[0]
        name = hf_models[0].rsplit("models--arcinstitute--", 1)[-1]
        model = name if name in E.MODELS else None

    # A venv built inside a container (e.g. an NGC PyTorch .sif) only works through that
    # container: its python is missing on the host, or it relies on the container's
    # system site-packages (torch, CUDA).
    cfg = {}
    for line in keys.get("VENVCFG", []):
        parts = line.split("|")
        if len(parts) == 3:
            cfg[parts[0]] = {"host_python": parts[1] == "hostok",
                             "system_site": parts[2].strip().lower() == "true"}
    sifs = keys.get("SIF", [])
    container = None
    if env and env[0] == "venv" and sifs:
        c = cfg.get(env[1], {})
        if not c.get("host_python", True) or c.get("system_site"):
            container = sifs[0]

    s = {"missing_root": keys.get("MISSING", [None])[0], "env": env,
         "env_has_evo2": bool(env and has_evo2(env[1])), "all_envs": envs,
         "checkpoint": pt, "all_checkpoints": pts, "model": model, "setup": "", "python": "",
         "hf_home": hf_home, "container": container, "all_sifs": sifs, "container_tool": ""}
    if container:
        tool = (keys.get("APPTAINER") or [""])[0]
        mods = keys.get("APPMOD", [])
        mods.sort(key=lambda m: (0 if m.lower().startswith("apptainer") else 1, m))
        if not tool and mods:
            s["setup"] = "module load %s" % mods[0]
            tool = "apptainer" if mods[0].lower().startswith("apptainer") else "singularity"
        s["container_tool"] = tool or ""
        s["python"] = '%s exec --nv "%s" "%s/bin/python"' % (tool or "apptainer", container,
                                                             env[1])
    elif env and env[0] == "venv":
        s["setup"] = 'source "%s/bin/activate"' % env[1]
        s["python"] = "python"
    elif env:                                   # conda env: its python works without conda
        s["setup"] = 'export PATH="%s/bin:$PATH"' % env[1]
        s["python"] = "%s/bin/python" % env[1]
    return s


_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC 8 hyperlinks etc.
                   r"|\x1b\[[0-9;?]*[ -/]*[@-~]"                  # colours, cursor moves
                   r"|\x1b[@-Z\\-_]")
_LIB_RECORD = re.compile(r"\b(StripedHyena|vortex)\b.*\b(INFO|DEBUG)\b|\b(INFO|DEBUG)\b.*"
                         r"\b(StripedHyena|vortex)\b", re.I)
_LIB_CONT = re.compile(r"^\s*(layer_idx\s*=|for block\b|\S*\.py(:\d+)?\s*$|"
                       r"[\w./-]*site-packages\S*\s*$|\d+\s*$)")


KNOWN_ERRORS = [
    (r"libcuda\.so cannot found",
     "Triton could not find the GPU driver (libcuda.so) inside the container. The current "
     "evo2_embed.py fixes this by itself - make sure the new version is next to the "
     "notebook, then run the test again."),
    (r"No module named 'torch'|No module named 'evo2'",
     "The job used a Python without torch/evo2. Use Detect on the Settings tab, or check "
     "the setup lines and Python command."),
    (r"OutOfMemoryError|CUDA out of memory",
     "The GPU ran out of memory. Lower 'Chunk (bp)' on the Settings tab."),
    (r"transformer_engine|FP8|fp8",
     "This model or setup needs FP8 (an H100-class GPU). On the A40s use a 7B model."),
    (r"command not found: apptainer|apptainer: command not found|singularity: command not found",
     "apptainer is not available on the compute node. Add the line that loads it (e.g. "
     "module load Apptainer/...) to the setup lines."),
    (r"FileNotFoundError|No such file or directory.*\.pt",
     "A file was not found - check the weights path on the Settings tab (or click Detect)."),
]


def clean_log(text, keep=40):
    """Make a job log readable: drop terminal colour/link codes and fold the model
    library's many INFO messages (one or more lines each, one per model block) into a
    single progress line. Keeps the last `keep` lines."""
    text = _ANSI.sub("", (text or "").replace("\r\n", "\n").replace("\r", "\n"))
    out, n_msgs, last_layer, in_lib = [], 0, None, False

    def flush():
        if n_msgs:
            out.append("  ... model loading: %d library messages hidden%s"
                       % (n_msgs, "" if last_layer is None
                          else ", last layer placed on GPU: %s" % last_layer))

    for line in text.split("\n"):
        if not line.strip():
            continue
        m = re.search(r"layer_idx\s*=\s*(\d+)", line)
        if m:
            last_layer = m.group(1)
        if _LIB_RECORD.search(line):
            n_msgs, in_lib = n_msgs + 1, True
            continue
        if in_lib and _LIB_CONT.search(line):
            continue
        in_lib = False
        flush()
        n_msgs, last_layer = 0, None
        out.append(re.sub(r"\s{3,}", "  ", line.rstrip()))
    flush()
    return "\n".join(out[-keep:])


def _shq(x):
    import shlex
    return shlex.quote(x)


def _human_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000:
            return "%.0f %s" % (n, unit)
        n /= 1000.0
    return "%.0f PB" % n


# ----------------------------------------------------------------------------- launch
def launch(remote_base="~/evo2_jobs"):
    """Build and display the Evo 2 embeddings UI.

    remote_base : each run gets its own folder remote_base/<name>_<timestamp>/ on the cluster.
    """
    try:
        os.chdir(str(_HERE))
    except OSError:
        pass

    conn = ConnectionPanel()
    settings = _load_json(SETTINGS_FILE, {})
    history = _load_json(HISTORY_FILE, [])
    state = {"fasta_text": None, "fasta_name": None, "records": [], "poll": None}

    LAY = W.Layout(width="460px")
    ST = {"description_width": "130px"}

    # ============================================================== 1. input
    up = W.FileUpload(accept=".fasta,.fa,.fna,.ffn,.fas,.txt", multiple=False,
                      description="Upload FASTA")
    in_or = W.Text(value="", placeholder="optional: a FASTA path already on the cluster",
                   description="...or cluster path", layout=W.Layout(width="620px"), style=ST)
    in_info = W.HTML("<i>No file yet. Upload a FASTA (.fasta, .fa, .fna) file.</i>")
    in_table = W.HTML()

    def _on_upload(_):
        files = _uploaded_files(up)
        if not files:
            return
        name, data = files[-1]
        text = data.decode("utf-8", errors="replace")
        try:
            recs = E.clean_sequences(E.read_fasta(text))
        except ValueError as e:
            in_info.value = "<b style='color:#b00'>Could not read %s:</b> %s" % (
                html.escape(name), html.escape(str(e)))
            in_table.value, state["records"], state["fasta_text"] = "", [], None
            _preview()
            return
        if not recs:
            in_info.value = "<b style='color:#b00'>%s has no '>' records.</b>" % html.escape(name)
            state["records"], state["fasta_text"] = [], None
            _preview()
            return
        state.update(fasta_text=text, fasta_name=name, records=recs)
        in_or.value = ""
        rows = E.summarize(recs)
        lens = [r["length"] for r in rows if r["status"] == "ok"]
        skipped = sum(r["status"] != "ok" for r in rows)
        flagged = sum(bool(r["notes"]) for r in rows)
        info = ["<b>%s</b>: %d sequence(s), %s bp in total"
                % (html.escape(name), len(rows), "{:,}".format(sum(lens)))]
        if lens:
            info.append("length min / median / max: %d / %d / %d bp"
                        % (min(lens), statistics.median(lens), max(lens)))
        if skipped:
            info.append("<span style='color:#b00'>%d will be skipped (see notes)</span>" % skipped)
        elif flagged:
            info.append("%d with notes (see table)" % flagged)
        else:
            info.append("all sequences look like clean DNA")
        in_info.value = "<br>".join(info)
        in_table.value = _table(rows, ["id", "length", "gc_percent", "n_count", "status", "notes"])
        lens_ok = [len(r["seq"]) for r in recs if not r["skip"]]
        if lens_ok and all(l % 3 == 0 for l in lens_ok):
            w_codon.value = True          # every sequence is a whole number of codons
        if not w_name.value.strip() or w_name.value == "evo2":
            w_name.value = re.sub(r"[^A-Za-z0-9_-]", "_", pathlib.Path(name).stem)[:40] or "evo2"
        _preview()

    up.observe(_on_upload, "value")
    in_or.observe(lambda *_: _preview(), "value")

    tab_input = W.VBox([
        W.HTML("Upload the sequences to embed. They are checked here before anything is "
               "sent to the cluster: lower case, RNA (U) and ambiguous bases are fixed, and "
               "protein or empty records are flagged and skipped."),
        up, in_info, in_table,
        W.HTML("<hr><small>Large file already on the cluster? Give its full path instead "
               "of uploading (it is not previewed).</small>"), in_or,
    ])

    # ============================================================= 2. settings
    model_opts = [("%s  -  %s" % (k, v["note"]), k) for k, v in E.MODELS.items()]
    w_model = W.Dropdown(options=model_opts, value=settings.get("model", E.DEFAULT_MODEL),
                         description="Model", layout=W.Layout(width="620px"), style=ST)
    w_layers = W.Text(value=settings.get("layers", E.DEFAULT_LAYER),
                      description="Layer(s)", layout=LAY, style=ST,
                      placeholder="comma-separated, e.g. blocks.28.mlp.l3, blocks.20.mlp.l3")
    w_mean = W.Checkbox(value=True, description="Per sequence - one vector per sequence "
                        "(mean over its bases)", layout=W.Layout(width="620px"), indent=False)
    w_tok = W.Checkbox(value=True, description="Per base - one vector for every nucleotide",
                       layout=W.Layout(width="620px"), indent=False)
    w_codon = W.Checkbox(value=False, description="Per residue - one vector per codon "
                         "(coding sequences only)", layout=W.Layout(width="620px"), indent=False)
    w_frame = W.Dropdown(options=[("codon 1 starts at base 1", 0), ("... at base 2", 1),
                                  ("... at base 3", 2)], value=0, description="Reading frame",
                         layout=LAY, style=ST)
    w_loglik = W.Checkbox(value=True, description="Also score each sequence (log-likelihood: "
                          "how natural it looks to the model)",
                          layout=W.Layout(width="620px"), indent=False)
    w_perfile = W.Checkbox(value=True, description="Also write one file per sequence "
                           "(per_sequence/<id>.npz)", layout=W.Layout(width="620px"),
                           indent=False)
    w_csv_mean = W.Checkbox(value=True, description="per sequence", indent=False,
                            layout=W.Layout(width="180px"))
    w_csv_base = W.Checkbox(value=True, description="per base", indent=False,
                            layout=W.Layout(width="150px"))
    w_csv_res = W.Checkbox(value=False, description="per residue", indent=False,
                           layout=W.Layout(width="160px"))
    csv_note = W.HTML("<small>CSV opens in Excel and labels its rows and columns, but is "
                      "much larger than .npz. Per-base and per-residue CSVs are written "
                      "one file per sequence, under <code>csv/</code>.</small>")
    codon_note = W.HTML("<small>Evo 2 is a DNA model: it has one vector per <b>base</b>, not "
                        "per amino acid. For a coding sequence, the per-residue vector is the "
                        "mean of its codon's 3 bases.</small>")
    w_chunk = W.BoundedIntText(value=settings.get("chunk", 8192), min=0, max=1_048_576,
                               description="Chunk (bp)", layout=LAY, style=ST)
    set_note = W.HTML()

    w_setup = W.Textarea(value=settings.get("setup", ""),
                         placeholder="lines that make `import evo2` work on a GPU node, e.g.\n"
                                     "module load Anaconda3\n"
                                     "source activate /path/to/evo2-env\n"
                                     "  - or -\n"
                                     "source /path/to/evo2-venv/bin/activate",
                         description="Setup lines", layout=W.Layout(width="620px", height="110px"),
                         style=ST)
    w_python = W.Text(value=settings.get("python", "python"), description="Python command",
                      layout=LAY, style=ST,
                      placeholder="python  - or -  apptainer exec --nv /path/evo2.sif python")
    w_ckpt = W.Text(value=settings.get("checkpoint", ""), description="Weights file (.pt)",
                    layout=W.Layout(width="620px"), style=ST,
                    placeholder="optional: local checkpoint, e.g. /path/evo2_7b.pt")
    w_hf = W.Text(value=settings.get("hf_home", ""), description="HF cache (HF_HOME)",
                  layout=W.Layout(width="620px"), style=ST,
                  placeholder="optional: folder where the weights were downloaded")
    w_root = W.Text(value=settings.get("evo2_root", ""), description="Evo 2 folder",
                    layout=W.Layout(width="520px"), style=ST,
                    placeholder="where you installed or downloaded Evo 2, e.g. ~/models/evo2")
    b_detect = W.Button(description="Detect", icon="search", button_style="info",
                        tooltip="Look in that folder on the cluster for the Python "
                                "environment and the model weights")
    det_out = W.HTML()

    def _detect(_=None):
        root = w_root.value.strip()
        if not root:
            det_out.value = "<small style='color:#b00'>Enter the folder first.</small>"
            return
        if not conn.ok:
            det_out.value = "<small style='color:#b00'>Not connected to the cluster.</small>"
            return
        b_detect.disabled, b_detect.description = True, "Looking..."
        try:
            rc, out, err = conn.cl.run(detect_command(root), timeout=180)
        finally:
            b_detect.disabled, b_detect.description = False, "Detect"
        s = parse_detect(out)
        msg = []
        if s["missing_root"]:
            det_out.value = ("<small style='color:#b00'>%s does not exist on the cluster."
                             "</small>" % html.escape(s["missing_root"]))
            return
        if s["container"]:
            msg.append("Container: <code>%s</code> (the environment below was built inside "
                       "it, so the job runs Python through it)" % html.escape(s["container"]))
            if not s["container_tool"]:
                msg.append("<span style='color:#b00'>Neither apptainer nor singularity was found "
                           "on the login node, nor as a module.</span> Add the line that makes "
                           "<code>apptainer</code> available to the setup lines.")
        if s["env"]:
            msg.append("Python environment (%s): <code>%s</code>%s" % (
                s["env"][0], html.escape(s["env"][1]),
                "" if s["env_has_evo2"] else
                " <span style='color:#a60'>- evo2 not seen in it; the test will tell</span>"))
            w_setup.value, w_python.value = s["setup"], s["python"]
            if len(s["all_envs"]) > 1:
                msg.append("<small>also found: %s</small>" % html.escape(
                    ", ".join(p for _k, p in s["all_envs"] if p != s["env"][1])))
        else:
            msg.append("<span style='color:#b00'>No Python environment (venv or conda) found "
                       "in or next to this folder.</span> Fill in the setup lines by hand.")
        if s["checkpoint"]:
            msg.append("Weights: <code>%s</code>" % html.escape(s["checkpoint"]))
            w_ckpt.value, w_hf.value = s["checkpoint"], s["hf_home"]
            if s["model"]:
                w_model.value = s["model"]
            if len(s["all_checkpoints"]) > 1:
                msg.append("<small>also found: %s</small>" % html.escape(
                    ", ".join(s["all_checkpoints"][1:])))
        elif s["hf_home"]:
            msg.append("Weights: Hugging Face cache <code>%s</code>%s" % (
                html.escape(s["hf_home"]), (" (model %s)" % s["model"]) if s["model"] else ""))
            w_ckpt.value, w_hf.value = "", s["hf_home"]
            if s["model"]:
                w_model.value = s["model"]
        else:
            msg.append("<span style='color:#b00'>No Evo 2 weights (.pt) found</span> in the "
                       "folder, next to it, or in ~/.cache/huggingface. Download them on the "
                       "login node first (compute nodes have no internet).")
        settings["evo2_root"] = root
        _save_settings()
        det_out.value = "<small>%s<br>Next: <b>Test environment</b> on the Run tab.</small>" \
            % "<br>".join(msg)

    b_detect.on_click(_detect)

    env_box = W.Accordion(children=[W.VBox([
        W.HTML("<small>How Evo 2 is installed on the cluster. Compute nodes have no "
               "internet, so the package <b>and the model weights</b> must already be on "
               "disk. Easiest: give the folder you installed it in and click <b>Detect</b>. "
               "Set once - it is remembered for you.</small>"),
        W.HBox([w_root, b_detect]), det_out,
        W.HTML("<small>Filled in by Detect, or by hand:</small>"),
        w_setup, w_python, w_ckpt, w_hf])])
    env_box.set_title(0, "Evo 2 on the cluster (set once)")
    env_box.selected_index = None if settings.get("setup") else 0

    w_name = W.Text(value="evo2", description="Run name", layout=LAY, style=ST)
    w_cpus = W.BoundedIntText(value=8, min=1, max=32, description="CPUs", layout=LAY, style=ST)
    w_mem = W.BoundedIntText(value=64, min=8, max=250, description="Memory (GB)",
                             layout=LAY, style=ST)
    w_time = W.Text(value="02:00:00", description="Wall time", layout=LAY, style=ST)
    w_dir = W.Text(value=remote_base, description="Cluster folder", layout=LAY, style=ST)
    res_box = W.Accordion(children=[W.VBox([w_name, w_cpus, w_mem, w_time, w_dir])])
    res_box.set_title(0, "Job resources (1 GPU, defaults are fine for most runs)")
    res_box.selected_index = None

    tab_settings = W.VBox([w_model, w_layers,
                           W.HTML("<b>Output</b> <small>(sequences are treated independently; "
                                  "nothing is compared across them)</small>"),
                           w_mean, w_tok, w_codon, codon_note, w_frame, w_loglik, w_perfile,
                           W.HTML("<b>Readable CSV copies</b>"),
                           W.HBox([w_csv_mean, w_csv_base, w_csv_res]), csv_note,
                           w_chunk, set_note, env_box, res_box])

    # ================================================================== 3. run
    prev = W.Textarea(value="", layout=W.Layout(width="860px", height="300px"), disabled=True)
    run_out = W.Output()
    b_test = W.Button(description="Test environment", icon="stethoscope",
                      tooltip="Short GPU job: imports evo2, loads the weights, embeds 64 bp")
    b_val = W.Button(description="Validate", icon="check")
    b_sub = W.Button(description="Run Evo 2", icon="play", button_style="primary")

    def _layers():
        return [x for x in re.split(r"[,\s]+", w_layers.value.strip()) if x]

    def _pool():
        return [p for p, w in (("mean", w_mean), ("tokens", w_tok), ("codon", w_codon))
                if w.value]

    def _body(check=False, fasta="input.fasta"):
        lines = [l.rstrip() for l in w_setup.value.replace("\r", "").split("\n") if l.strip()]
        lines += ["", "# compute nodes have no internet: never try to download weights",
                  "export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1",
                  "export NO_COLOR=1 TERM=dumb   # plain text in run.log"]
        if w_hf.value.strip():
            lines.append('export HF_HOME="%s"' % w_hf.value.strip())
        cmd = [w_python.value.strip() or "python", "evo2_embed.py"]
        if check:
            cmd += ["--check", "--load-model"]
        else:
            cmd += ["--fasta", fasta, "--out", "results"]
            cmd += ["--pool"] + _pool() + ["--chunk", str(w_chunk.value)]
            if w_codon.value:
                cmd += ["--frame", str(w_frame.value)]
            csv = [c for c, w in (("mean", w_csv_mean), ("base", w_csv_base),
                                  ("residue", w_csv_res)) if w.value]
            cmd += ["--csv"] + csv
            if not w_loglik.value:
                cmd += ["--no-loglik"]
            if w_perfile.value:
                cmd += ["--per-file"]
        cmd += ["--model", w_model.value, "--layers"] + _layers()
        if w_ckpt.value.strip():
            cmd += ["--checkpoint", '"%s"' % w_ckpt.value.strip()]
        lines += ["", "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || true",
                  " ".join(cmd)]
        return "\n".join(lines)

    def _script(check=False, fasta="input.fasta"):
        return S.build_script(jobname=("envtest" if check else w_name.value.strip() or "evo2"),
                              partition="gpu", nodes=1, cpus=w_cpus.value, mem_gb=w_mem.value,
                              gpus=1, walltime=("00:30:00" if check else w_time.value.strip()),
                              body=_body(check, fasta))

    def _preview(*_):
        prev.value = _script()
        # size estimate for per-base output
        n_bp = sum(len(r["seq"]) for r in state["records"] if not r["skip"])
        notes = []
        if w_tok.value and n_bp:
            est = n_bp * EVO2_DIM_7B * 2 * max(1, len(_layers()))
            notes.append("Per-base output will be about <b>%s</b> (%s bp x %d values x %d "
                         "layer(s), float16)." % (_human_bytes(est), "{:,}".format(n_bp),
                                                  EVO2_DIM_7B, max(1, len(_layers()))))
        if w_codon.value and state["records"]:
            bad = [r["id"] for r in state["records"]
                   if not r["skip"] and (len(r["seq"]) - w_frame.value) % 3]
            if bad:
                notes.append("Per-residue output: %d sequence(s) are not a whole number of "
                             "codons in this frame (%s%s); the leftover bases are ignored."
                             % (len(bad), ", ".join(bad[:3]), " ..." if len(bad) > 3 else ""))
        n_layers = max(1, len(_layers()))
        csv_bytes = 0
        if n_bp and w_csv_base.value and w_tok.value:
            csv_bytes += n_bp * EVO2_DIM_7B * 10 * n_layers      # ~10 chars per number
        if n_bp and w_csv_res.value and w_codon.value:
            csv_bytes += (n_bp // 3) * EVO2_DIM_7B * 10 * n_layers
        if csv_bytes:
            notes.append("CSV copies will add about <b>%s</b> (text is far bigger than "
                         "the .npz; untick them if that is awkward)." % _human_bytes(csv_bytes))
        if w_csv_base.value and not w_tok.value:
            notes.append("<span style='color:#a60'>'per base' CSV needs the per-base output "
                         "ticked above.</span>")
        if w_csv_res.value and not w_codon.value:
            notes.append("<span style='color:#a60'>'per residue' CSV needs the per-residue "
                         "output ticked above.</span>")
        longest = max([len(r["seq"]) for r in state["records"]] or [0])
        if w_chunk.value and longest > w_chunk.value:
            notes.append("Sequences longer than %d bp are split into chunks embedded "
                         "separately; each chunk only sees its own context." % w_chunk.value)
        if E.MODELS.get(w_model.value, {}).get("needs_fp8"):
            notes.append("<span style='color:#b00'>This model needs an FP8 (H100-class) GPU; "
                         "the cluster's GPUs are %s. Pick a 7B model.</span>"
                         % (S.PARTITIONS.get("gpu", {}).get("gpu_type") or "not FP8-capable"))
        set_note.value = "<small>%s</small>" % "<br>".join(notes)

    for wdg in (w_model, w_layers, w_mean, w_tok, w_codon, w_frame, w_loglik, w_perfile,
                w_csv_mean, w_csv_base, w_csv_res,
                w_chunk, w_setup, w_python, w_ckpt, w_hf,
                w_name, w_cpus, w_mem, w_time):
        wdg.observe(_preview, "value")

    def _validate(check=False):
        errs, warns = S.validate("gpu", w_cpus.value, w_mem.value, 1,
                                 "00:30:00" if check else w_time.value.strip(), _body(check))
        if not check:
            if not state["fasta_text"] and not in_or.value.strip():
                errs.append("No FASTA: upload one on the Input tab (or give a cluster path).")
            elif state["records"] and all(r["skip"] for r in state["records"]):
                errs.append("Every sequence in the file would be skipped - nothing to embed.")
            if not _pool():
                errs.append("Choose at least one output (per sequence and/or per base).")
            if in_or.value.strip() and not in_or.value.strip().startswith(("/", "~")):
                errs.append("The cluster FASTA path must be absolute (start with / or ~).")
        ck = w_ckpt.value.strip()
        if ck and not ck.endswith(".pt"):
            errs.append("'Weights file' must be a .pt file, not a folder (%s). Put the folder "
                        "in 'Evo 2 folder' and click Detect, or leave Weights empty and set "
                        "HF_HOME." % ck)
        elif ck and conn.ok:
            rc, _o, _e = conn.cl.run("test -f %s" % _shq(conn.cl.expand(ck)), timeout=60)
            if rc == 1:
                errs.append("Weights file not found on the cluster: %s" % ck)
        if not _layers():
            errs.append("Give at least one layer, e.g. %s." % E.DEFAULT_LAYER)
        for ln in _layers():
            if not re.fullmatch(r"[A-Za-z0-9_.]+", ln):
                errs.append("Layer name %r has unexpected characters." % ln)
        if E.MODELS.get(w_model.value, {}).get("needs_fp8"):
            errs.append("%s needs an FP8-capable (H100-class) GPU, which this cluster does "
                        "not have. Use evo2_7b or evo2_7b_base." % w_model.value)
        if not w_setup.value.strip() and (w_python.value.strip() or "python") == "python":
            warns.append("No setup lines: the job will use the node's default python, which "
                         "almost certainly lacks evo2. Fill in 'Evo 2 on the cluster' on the "
                         "Settings tab, then use Test environment.")
        return errs, warns

    def _report(errs, warns):
        for e in errs:
            print("ERROR  ", e)
        for w in warns:
            print("warning", w)
        if not errs and not warns:
            print("No problems found.")

    def _save_settings():
        settings.update(model=w_model.value, layers=w_layers.value, chunk=w_chunk.value,
                        setup=w_setup.value, python=w_python.value, checkpoint=w_ckpt.value,
                        hf_home=w_hf.value)
        _save_json(SETTINGS_FILE, settings)

    def _need_conn():
        if conn.ok:
            return False
        print("Not connected to the cluster - see the Status bar at the top.")
        return True

    def _submit(check):
        with run_out:
            clear_output()
            errs, warns = _validate(check)
            _report(errs, warns)
            if errs:
                print("\nFix the errors above first.")
                return
            if _need_conn():
                return
            _save_settings()
            cl = conn.cl
            name = "envtest" if check else (w_name.value.strip() or "evo2")
            name = re.sub(r"[^A-Za-z0-9_-]", "_", name)
            wd = cl.expand("%s/%s_%s" % (w_dir.value.strip().rstrip("/"), name,
                                        time.strftime("%Y%m%d-%H%M%S")))
            print("\ncluster folder:", wd)
            ok, msg = cl.put(str(WORKER), wd + "/evo2_embed.py")
            if not ok:
                print("Could not copy evo2_embed.py:", msg)
                return
            fasta = "input.fasta"
            if not check:
                if in_or.value.strip():
                    fasta = cl.expand(in_or.value.strip())
                else:
                    tmp = pathlib.Path(tempfile.mkdtemp()) / "input.fasta"
                    with open(str(tmp), "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(state["fasta_text"].replace("\r\n", "\n"))
                    ok, msg = cl.put(str(tmp), wd + "/input.fasta")
                    if not ok:
                        print("Could not copy the FASTA:", msg)
                        return
                print("staged FASTA and worker")
            res = cl.submit(_script(check, fasta), wd, name)
            if not res.ok:
                print("SUBMIT FAILED")
                print((res.stdout + res.stderr).strip()[:900])
                print("\nIMPORTANT: a transport error can follow a SUCCESSFUL sbatch. Check "
                      "the Results tab ('My jobs') before trying again.")
                return
            entry = {"job_id": res.job_id, "workdir": wd, "name": name,
                     "kind": "test" if check else "run", "model": w_model.value,
                     "fasta": state["fasta_name"] or in_or.value.strip() or None,
                     "submitted": time.strftime("%Y-%m-%d %H:%M")}
            history.insert(0, entry)
            del history[50:]
            _save_json(HISTORY_FILE, history)
            print("submitted. job id:", res.job_id)
            if check:
                print("\nThe test loads the model, so it can take a few minutes. Watch it on "
                      "the Results tab: CHECK OK at the end of the log means you are ready.")
            else:
                print("\nFollow it on the Results tab - results are fetched automatically "
                      "when the job finishes.")
            _refresh_jobs(select=res.job_id)
            tabs.selected_index = 3

    b_test.on_click(lambda _: _submit(True))
    b_val.on_click(lambda _: _val_print())
    b_sub.on_click(lambda _: _submit(False))

    def _val_print():
        with run_out:
            clear_output()
            _report(*_validate())

    tab_run = W.VBox([
        W.HTML("First time? Click <b>Test environment</b>: a short GPU job that checks evo2 "
               "imports and the weights load. Then <b>Run Evo 2</b>."),
        W.HBox([b_test, b_val, b_sub]), run_out,
        W.HTML("<b>Job script</b> (read-only - generated from the other tabs)"), prev,
    ])

    # ============================================================== 4. results
    r_jobs = W.Dropdown(options=[], description="Job", layout=W.Layout(width="760px"),
                        style={"description_width": "40px"})
    r_state = W.HTML()
    r_refresh = W.Button(description="Refresh", icon="refresh")
    r_fetch = W.Button(description="Fetch results", icon="download", button_style="success")
    r_cancel = W.Button(description="Cancel job", icon="stop", button_style="danger")
    r_auto = W.Checkbox(value=True, description="auto-refresh every 30 s", indent=False)
    r_log = W.Textarea(value="", layout=W.Layout(width="860px", height="220px"), disabled=True)
    r_out = W.HTML()

    def _label(e):
        return "%s  |  job %s  |  %s  |  %s%s" % (
            e["submitted"], e["job_id"], e["name"],
            "environment test" if e["kind"] == "test" else e.get("model", ""),
            ("  |  " + e["fasta"]) if e.get("fasta") else "")

    def _refresh_jobs(select=None):
        r_jobs.options = [(_label(e), e["job_id"]) for e in history]
        if select:
            r_jobs.value = select
        _update()

    def _entry():
        return next((e for e in history if e["job_id"] == r_jobs.value), None)

    def _update(*_):
        e = _entry()
        if not e or not conn.ok:
            r_state.value = "" if e else "<i>No jobs yet.</i>"
            return
        st = conn.cl.job_state(e["job_id"]) or "UNKNOWN"
        state["last_state"] = st
        colour = {"COMPLETED": "#080", "RUNNING": "#06c", "PENDING": "#a60"}.get(st, "#b00")
        r_state.value = ("<b>State:</b> <span style='color:%s'>%s</span> &nbsp; "
                         "<small>%s</small>" % (colour, st, html.escape(e["workdir"])))
        log = clean_log(conn.cl.tail(e["workdir"] + "/run.log", 400))
        done = st not in ("PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "UNKNOWN")
        if done and "exit=" not in (log or ""):
            # run.log lost its last lines (or was never written): Slurm's own copy may have them
            alt = clean_log(conn.cl.tail("%s/slurm-%s.out" % (e["workdir"], e["job_id"]), 400))
            if alt.strip() and alt.strip() != (log or "").strip():
                log = (log or "") + "\n----- slurm-%s.out -----\n%s" % (e["job_id"], alt)
            if "exit=" not in log:
                log += ("\n[the job ended without printing its exit line, so the error "
                        "message was cut off. Run on the cluster:  sacct -j %s -o "
                        "JobID,State,ExitCode,MaxRSS ]" % e["job_id"])
        r_log.value = log or "(no log yet)"
        if st == "PENDING":
            r_log.value += ("\n[pending] waiting for a GPU. The 3 GPU nodes are shared by the "
                            "whole institute; 'Why pending' is in SlurmBuilder's Monitor tab.")
        if st == "COMPLETED" and e["kind"] == "run":
            if not e.get("fetched"):
                _fetch()
            elif not r_out.value:
                _show_local(e)      # already downloaded: show it without fetching again
        return st

    def _show_local(e):
        """Render the results panel from the copy already on this machine."""
        local = RESULTS_DIR / ("%s_%s" % (e["name"], e["job_id"]))
        if not local.is_dir():
            e["fetched"] = False            # the folder was moved or deleted
            _save_json(HISTORY_FILE, history)
            return
        names = sorted(str(p.relative_to(local)) for p in local.rglob("*") if p.is_file())
        per_seq = [n for n in names if n.startswith("per_sequence" + os.sep)
                   or n.startswith("per_sequence/")]
        top = [n for n in names if n not in per_seq and os.sep not in n and "/" not in n]
        r_out.value = _results_html(local, top, [], per_seq)

    def _fetch(_=None):
        e = _entry()
        if not e or not conn.ok:
            return
        if e["kind"] == "test":
            log = r_log.value or ""
            if "CHECK OK" in log:
                r_out.value = "<b style='color:#080'>Environment OK - you can run Evo 2.</b>"
                return
            hint = next((h for pat, h in KNOWN_ERRORS if re.search(pat, log, re.I)), None)
            r_out.value = ("<b style='color:#b00'>The test did not finish with CHECK OK.</b><br>%s"
                           % (hint or "Read the log above; the usual causes are wrong setup "
                              "lines or weights that are not on disk."))
            return
        remote = e["workdir"] + "/results"
        names = conn.cl.listfiles(remote)          # includes per_sequence/<id>.npz
        if not names:
            r_out.value = "<i>No results folder yet (%s).</i>" % html.escape(remote)
            return
        local = RESULTS_DIR / ("%s_%s" % (e["name"], e["job_id"]))
        got, failed = [], []
        for n in names:
            ok, msg = conn.cl.get(remote + "/" + n, str(local / n))
            (got if ok else failed).append(n if ok else "%s (%s)" % (n, msg))
        # per-sequence files are listed as a group: one line each would flood the page
        per_seq = [n for n in got if n.startswith("per_sequence/")]
        got = [n for n in got if not n.startswith("per_sequence/")]
        e["fetched"] = True
        _save_json(HISTORY_FILE, history)
        r_out.value = _results_html(local, got, failed, per_seq)

    def _results_html(local, got, failed, per_seq=()):
        parts = ["<h4>Results</h4><small>Saved next to the notebook in %s</small><br>"
                 % html.escape(str(local))]
        info = _load_json(local / "run_info.json", {})
        if info:
            parts.append("<b>%d of %d</b> sequences embedded with <b>%s</b>, layer(s) %s, "
                         "dimension %s, in %s s on %s." % (
                             info.get("n_embedded", 0), info.get("n_sequences", 0),
                             html.escape(str(info.get("model"))),
                             html.escape(", ".join(info.get("layers", []))),
                             info.get("embedding_dim"), info.get("seconds"),
                             html.escape(str((info.get("gpu") or {}).get("name", "?")))))
        got = sorted(got, key=lambda n: (n != "README.txt", n))   # README first
        parts.append("<ul>%s%s</ul>" % (
            "".join("<li>%s</li>" % _download_link(local / n) for n in got),
            ("<li>%d file(s) in <code>per_sequence/</code>, one per sequence</li>"
             % len(per_seq)) if per_seq else ""))
        if failed:
            parts.append("<b style='color:#b00'>Not copied:</b> %s"
                         % html.escape(", ".join(failed)))
        parts.append(_files_table_html(local))
        parts.append(_per_sequence_html(local))
        parts.append("<small>Load in Python: <code>z = numpy.load('%s'); z['ids'], "
                     "z['%s']</code></small>" % (
                         html.escape(str(local / "embeddings_mean.npz")),
                         html.escape((info.get("layers") or [E.DEFAULT_LAYER])[0])))
        return "".join(parts)

    def _files_table_html(local):
        """The same table as README.txt, built from what this run actually wrote."""
        info = _load_json(local / "run_info.json", {})
        layers = info.get("layers") or [E.DEFAULT_LAYER]
        dim = info.get("embedding_dim")
        lengths, codons, n_ok = [], [], 0
        tsv = local / "sequences.tsv"
        if tsv.exists():
            lines = tsv.read_text().splitlines()
            cols = lines[0].split("\t") if lines else []
            for line in lines[1:]:
                v = dict(zip(cols, line.split("\t")))
                if v.get("status") == "ok":
                    n_ok += 1
                    lengths.append(v.get("length", 0))
                    codons.append(v.get("codons", 0))
        if not dim:                                   # older run, or mean not produced
            try:
                import numpy as np
                z = np.load(str(local / "embeddings_tokens.npz"))
                dim = int(z[z.files[0]].shape[1])
            except Exception:
                dim = "dim"
        csv = info.get("csv")
        if csv is None:                               # run predating the csv setting
            csv = (["mean"] if list(local.glob("embeddings_mean_*.csv")) else []) + \
                  (["base"] if list(local.glob("csv/*_per_base.csv")) else []) + \
                  (["residue"] if list(local.glob("csv/*_per_residue.csv")) else [])
        rows = E.output_rows(layers, dim, n_ok or info.get("n_embedded", 0), lengths, codons,
                             info.get("pooling") or ["mean"], csv,
                             loglik=(local / "logprob_per_base.npz").exists(),
                             per_file=(local / "per_sequence").is_dir())
        if not rows:
            return ""
        cols = [("level", "Level"), ("shape", "Shape"),
                ("key", "Key in per_sequence/&lt;id&gt;.npz"),
                ("combined", "Combined NumPy"), ("csv", "Readable CSV")]
        head = "".join("<th style='text-align:left;padding:3px 10px;font-weight:500'>%s</th>"
                       % h for _k, h in cols)
        body = []
        for r in rows:
            cells = []
            for k, _h in cols:
                v = r[k]
                if k == "level":
                    cell = html.escape(v)
                elif v in ("-", ""):
                    cell = "<span style='opacity:.5'>&mdash;</span>"
                elif v.startswith("not written"):
                    cell = "<i style='opacity:.7'>%s</i>" % html.escape(v)
                else:
                    cell = "<code>%s</code>" % html.escape(v)
                cells.append("<td style='padding:3px 10px;vertical-align:top'>%s</td>" % cell)
            body.append("<tr>%s</tr>" % "".join(cells))
        return ("<details style='margin-top:10px'><summary style='cursor:pointer'>"
                "<b>What's in these files?</b></summary>"
                "<div style='overflow:auto'><table style='border-collapse:collapse;"
                "font-size:12px;margin-top:6px'><tr>%s</tr>%s</table></div>"
                "<small>Each row is the same numbers in up to three places: in that "
                "sequence's own file, in the file holding all sequences at that level, "
                "and as CSV.</small></details>" % (head, "".join(body)))

    def _per_sequence_html(local):
        """What came out, one row per sequence. Sequences are independent, so nothing is
        compared across them."""
        try:
            import numpy as np
        except Exception:
            return ""
        rows = []
        tsv = local / "sequences.tsv"
        if not tsv.exists():
            return ""
        shapes = {}
        for fn, label in (("embeddings_tokens.npz", "per base"),
                          ("embeddings_codon.npz", "per residue")):
            try:
                z = np.load(str(local / fn))
            except Exception:
                continue
            for k in z.files:
                sid = k.rsplit("|", 1)[0]
                shapes.setdefault(sid, {})[label] = " x ".join(str(d) for d in z[k].shape)
        dim = None
        try:
            zm = np.load(str(local / "embeddings_mean.npz"))
            dim = str(zm[[k for k in zm.files if k != "ids"][0]].shape[1])
        except Exception:
            pass
        head = tsv.read_text().splitlines()
        cols = head[0].split("\t") if head else []
        for line in head[1:]:
            v = dict(zip(cols, line.split("\t")))
            sid = v.get("id", "")
            rows.append({"id": sid, "bases": v.get("length", ""),
                         "residues": v.get("codons", "") or "-",
                         "per sequence": dim or "-",
                         "per base": shapes.get(sid, {}).get("per base", "-"),
                         "per residue": shapes.get(sid, {}).get("per residue", "-"),
                         "mean log-lik": v.get("mean_loglik", "") or "-",
                         "status": v.get("status", "")})
        if not rows:
            return ""
        return ("<b>Per sequence</b> <small>(each sequence is independent; nothing is "
                "compared across them)</small>" +
                _table(rows, ["id", "bases", "residues", "per sequence", "per base",
                              "per residue", "mean log-lik", "status"]))

    def _cancel(_):
        e = _entry()
        if e and conn.ok:
            r_log.value = conn.cl.cancel(e["job_id"])

    def _poll():
        # Only asks the cluster while the selected job is still queued or running.
        while r_auto.value and state["poll"] is threading.current_thread():
            time.sleep(30)
            if state.get("last_state") not in ("PENDING", "RUNNING", "CONFIGURING",
                                               "COMPLETING", None):
                continue
            try:
                _update()
            except Exception:
                pass

    def _start_poll(*_):
        if r_auto.value:
            t = threading.Thread(target=_poll, daemon=True)
            state["poll"] = t
            t.start()
        else:
            state["poll"] = None

    def _on_job(*_):
        r_out.value, state["last_state"] = "", None
        _update()

    r_jobs.observe(_on_job, "value")
    r_refresh.on_click(lambda _: _update())
    r_fetch.on_click(_fetch)
    r_cancel.on_click(_cancel)
    r_auto.observe(_start_poll, "value")

    tab_results = W.VBox([r_jobs, W.HBox([r_refresh, r_fetch, r_cancel, r_auto]), r_state,
                          W.HTML("<b>Log</b> (last 40 lines of run.log, tidied)"), r_log, r_out])

    # ================================================================== page
    tabs = W.Tab(children=[tab_input, tab_settings, tab_run, tab_results])
    for i, t in enumerate(["1 · Input", "2 · Settings", "3 · Run", "4 · Results"]):
        tabs.set_title(i, t)

    _preview()
    display(W.VBox([W.HTML("<h2>Evo 2 Embeddings</h2>"), conn.widget, tabs]))
    conn.on_connect.append(lambda: _refresh_jobs(select=history[0]["job_id"] if history else None))
    conn.start()
    _start_poll()
    return None
