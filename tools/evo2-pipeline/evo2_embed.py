#!/usr/bin/env python3
"""Compute Evo 2 embeddings for every sequence in a FASTA file.

Runs inside a Slurm GPU job (the Evo2Embeddings notebook writes and submits that job),
but works on its own too:

    python evo2_embed.py --fasta seqs.fasta --out results/
    python evo2_embed.py --fasta seqs.fasta --model evo2_7b --layers blocks.28.mlp.l3 \
                         --pool mean tokens --chunk 8192 --out results/
    python evo2_embed.py --check            # environment test: imports, GPU, weights

Outputs (in --out):
    embeddings_mean.npz         ids + one (n_sequences, dim) matrix per layer
    embeddings_mean_<layer>.csv the same matrix as a table: id, then dim columns
    embeddings_tokens.npz       per-base embeddings, key "<id>|<layer>", shape (length, dim)
    embeddings_codon.npz        per-codon ("per-residue") embeddings, key "<id>|<layer>",
                                shape (n_codons, dim) - the mean of each codon's 3 bases
    per_sequence/<id>.npz       everything for one sequence on its own (sequences are
                                independent, so this is usually the easiest layout)
    sequences.tsv               id, length, chunks used, status for every sequence
    run_info.json               model, layers, versions, GPU, timings - for reproducibility

The FASTA helpers at the top import nothing outside the standard library, so the
notebook can use them to preview a file without torch or evo2 installed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

DEFAULT_MODEL = "evo2_7b"
DEFAULT_LAYER = "blocks.28.mlp.l3"

# Which checkpoints this GPU generation can run. Biocluster's GPUs are A40 (Ampere,
# compute capability 8.6). Evo 2's 1B, 20B and 40B checkpoints need FP8 through
# Transformer Engine on a Hopper-class GPU (8.9+); the 7B checkpoints run in bfloat16.
MODELS = {
    "evo2_7b":       {"needs_fp8": False, "note": "7B, 1M context - recommended"},
    "evo2_7b_base":  {"needs_fp8": False, "note": "7B, 8K context"},
    "evo2_7b_262k":  {"needs_fp8": False, "note": "7B, 262K context"},
    "evo2_1b_base":  {"needs_fp8": True,  "note": "1B - needs an FP8 (H100-class) GPU"},
    "evo2_20b":      {"needs_fp8": True,  "note": "20B - needs an FP8 (H100-class) GPU"},
    "evo2_40b":      {"needs_fp8": True,  "note": "40B - needs FP8 and several GPUs"},
    "evo2_40b_base": {"needs_fp8": True,  "note": "40B - needs FP8 and several GPUs"},
}


# ------------------------------------------------------------------------------ FASTA
def read_fasta(text):
    """Parse FASTA text. Returns a list of dicts: id, description, raw (sequence as given).

    Accepts Windows/Mac line endings, blank lines and lower case. Text before the first
    '>' is an error, because it usually means the file is not FASTA at all.
    """
    records, cur = [], None
    for n, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith(">"):
            head = line[1:].strip()
            rid, _, desc = head.partition(" ")
            cur = {"id": rid or "seq%d" % (len(records) + 1), "description": desc.strip(),
                   "parts": []}
            records.append(cur)
        elif cur is None:
            raise ValueError("Line %d comes before any '>' header - this does not look "
                             "like a FASTA file." % n)
        else:
            cur["parts"].append(line)
    for r in records:
        r["raw"] = "".join(r.pop("parts"))
    return records


def clean_sequences(records):
    """Normalise each record for Evo 2 (a DNA model) and collect warnings.

    Adds 'seq' (cleaned) and 'warnings' to every record; makes ids unique. Rules:
    upper-case; U -> T (RNA); gaps ('-', '.') and spaces removed; other IUPAC codes
    (R, Y, N, ...) -> N. A record with protein-looking or empty sequence is flagged
    'skip' so it is not sent to the model.
    """
    seen = {}
    for r in records:
        w = []
        s = re.sub(r"[\s\-\.\*]", "", r["raw"].upper())
        if "U" in s and "T" not in s:
            s = s.replace("U", "T")
            w.append("RNA (U) converted to DNA (T)")
        letters = set(s)
        bad = letters - set("ACGTN")
        protein_only = set("EFILPQ")              # letters that are not nucleotide codes
        if letters & protein_only:
            w.append("contains %s - looks like protein, not DNA; skipped"
                     % ",".join(sorted(letters & protein_only)))
            r["skip"] = True
        elif bad:
            n_bad = sum(s.count(c) for c in bad)
            s = re.sub("[^ACGTN]", "N", s)
            w.append("%d ambiguous base(s) (%s) set to N" % (n_bad, ",".join(sorted(bad))))
        if not s:
            w.append("empty sequence; skipped")
            r["skip"] = True
        r["seq"] = s
        r.setdefault("skip", False)
        if r["id"] in seen:
            seen[r["id"]] += 1
            new = "%s_%d" % (r["id"], seen[r["id"]])
            w.append("duplicate id %r renamed to %r" % (r["id"], new))
            r["id"] = new
        else:
            seen[r["id"]] = 1
        r["warnings"] = w
    return records


def summarize(records):
    """One row per record for previews: id, length, GC%, N count, status."""
    rows = []
    for r in records:
        s = r["seq"]
        acgt = sum(s.count(c) for c in "ACGT")
        gc = 100.0 * (s.count("G") + s.count("C")) / acgt if acgt else 0.0
        rows.append({"id": r["id"], "length": len(s), "gc_percent": round(gc, 1),
                     "n_count": s.count("N"),
                     "status": "skip" if r["skip"] else "ok",
                     "notes": "; ".join(r["warnings"])})
    return rows


# ----------------------------------------------------------------------- CUDA driver
LIBCUDA_CANDIDATES = [
    "/.singularity.d/libs",                 # Apptainer/Singularity --nv: the host driver
    "/usr/lib64", "/usr/lib/x86_64-linux-gnu", "/usr/lib",
    "/usr/local/nvidia/lib64", "/usr/local/nvidia/lib",
]


def ensure_libcuda(workdir=None, candidates=None, ldconfig_text=None):
    """Make Triton (used by Evo 2) find the NVIDIA driver as `libcuda.so`.

    Triton links against the unversioned name `libcuda.so`. Inside an Apptainer container
    started with --nv, the host driver is only present as /.singularity.d/libs/libcuda.so.1,
    so Triton stops with "libcuda.so cannot found". Fix: a folder holding a `libcuda.so`
    link to the real driver, named in TRITON_LIBCUDA_PATH. Returns a note, or None if
    nothing was needed. The folder sits in the job's working directory, which the
    container can always see (node-local /scratch may not be bound into it).
    """
    if os.environ.get("TRITON_LIBCUDA_PATH"):
        return None
    if ldconfig_text is None:
        try:
            import subprocess
            ldconfig_text = subprocess.run(["/sbin/ldconfig", "-p"], capture_output=True,
                                           text=True, timeout=30).stdout
        except Exception:
            ldconfig_text = ""
    found = [l.split("=>")[-1].strip() for l in ldconfig_text.splitlines()
             if re.search(r"\blibcuda\.so(\.1)?\s", l + " ")]
    if any(p.endswith("/libcuda.so") and "/compat/" not in p for p in found):
        return None                                         # Triton will manage
    driver = None
    for d in (candidates or LIBCUDA_CANDIDATES):
        p = os.path.join(d, "libcuda.so.1")
        if os.path.exists(p):
            driver = p
            break
    if driver is None:                                      # last resort: what ldconfig saw
        real = [p for p in found if "/compat/" not in p] or found
        driver = real[0] if real else None
    if driver is None:
        return "no libcuda.so.1 found - Triton may fail (is the GPU visible? --nv given?)"
    link_dir = os.path.join(workdir or os.getcwd(), ".libcuda")
    try:
        os.makedirs(link_dir, exist_ok=True)
        link = os.path.join(link_dir, "libcuda.so")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(driver, link)
    except OSError as e:
        return "could not create a libcuda.so link (%s) - Triton may fail" % e
    os.environ["TRITON_LIBCUDA_PATH"] = link_dir
    return "TRITON_LIBCUDA_PATH=%s (libcuda.so -> %s)" % (link_dir, driver)


# ------------------------------------------------------------------------ embedding
def _safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _gpu_info(torch):
    if not torch.cuda.is_available():
        return None
    p = torch.cuda.get_device_properties(0)
    return {"name": p.name, "memory_gb": round(p.total_memory / 1e9, 1),
            "compute_capability": "%d.%d" % (p.major, p.minor)}


def load_model(name, checkpoint=None):
    from evo2 import Evo2
    if checkpoint:
        return Evo2(name, local_path=checkpoint)
    return Evo2(name)


def check_layers(model, layers):
    """Fail early, with the valid choices, if a layer name does not exist."""
    bad = []
    for ln in layers:
        try:
            model.model.get_submodule(ln)
        except Exception:
            bad.append(ln)
    if bad:
        blocks = sorted({m.group(0) for m in
                         (re.match(r"blocks\.\d+", n) for n, _ in model.model.named_modules())
                         if m}, key=lambda x: int(x.split(".")[1]))
        raise SystemExit("Unknown layer(s): %s\nThis model has %s ... %s; a typical choice "
                         "is blocks.<N>.mlp.l3." % (", ".join(bad), blocks[0], blocks[-1]))


def codon_pool(arr, frame=0):
    """Average each codon's 3 base vectors -> one vector per codon ("per residue").

    Evo 2 is a DNA model: it has one vector per base, not per amino acid. For a coding
    sequence, the per-residue vector is the mean of the 3 bases of its codon. `frame` is
    the 0-based offset of the first complete codon. A trailing partial codon is dropped.
    Returns (array of shape (n_codons, dim), n_bases_dropped).
    """
    import numpy as np
    body = arr[frame:]
    n_codons = len(body) // 3
    dropped = (len(arr) - frame) - n_codons * 3 + frame
    if n_codons == 0:
        return np.zeros((0, arr.shape[1]), dtype=arr.dtype), len(arr)
    return body[:n_codons * 3].reshape(n_codons, 3, arr.shape[1]).mean(axis=1), dropped


def embed_one(model, torch, seq, layers, chunk, want_loglik=True):
    """Embed one sequence.

    Returns ({layer: (length, dim) float32 array}, n_chunks, logprobs) where `logprobs`
    holds the model's log-probability of each observed base given the ones before it
    (None if not wanted). The first base of each chunk has no preceding context, so it
    gets no score and is left as NaN.

    Sequences longer than `chunk` are cut into consecutive windows that are embedded
    separately and joined back together (each window sees only its own context).
    """
    import numpy as np
    out = {ln: [] for ln in layers}
    lps = []
    step = chunk if chunk and chunk > 0 else len(seq)
    for i in range(0, len(seq), step):
        piece = seq[i:i + step]
        toks = model.tokenizer.tokenize(piece)
        ids = torch.tensor(toks, dtype=torch.int).unsqueeze(0)
        if torch.cuda.is_available():
            ids = ids.to("cuda:0")
        with torch.no_grad():
            logits, emb = model(ids, return_embeddings=True, layer_names=layers)
        for ln in layers:
            out[ln].append(emb[ln][0].float().cpu().numpy())
        if want_loglik:
            lps.append(_logprobs(torch, logits, ids))
        del emb, logits
    res = {ln: np.concatenate(v, axis=0) for ln, v in out.items()}
    lp = np.concatenate(lps) if want_loglik and lps else None
    return res, (len(seq) + step - 1) // step, lp


def _logprobs(torch, logits, ids):
    """log P(base_i | bases before it) for one chunk; position 0 has no context -> NaN."""
    import numpy as np
    t = logits[0] if isinstance(logits, (tuple, list)) else logits
    if t.ndim == 3:
        t = t[0]
    lp = torch.log_softmax(t.float(), dim=-1)
    tgt = ids[0].long()
    got = lp[:-1].gather(-1, tgt[1:].unsqueeze(-1)).squeeze(-1).cpu().numpy()
    return np.concatenate([np.array([np.nan], dtype=np.float32), got.astype(np.float32)])


def _write_matrix_csv(path, matrix, row_labels, row_header):
    """CSV with one row per position/residue/sequence: label columns, then d0..dN."""
    import numpy as np
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(",".join(row_header) + "," +
                 ",".join("d%d" % i for i in range(matrix.shape[1])) + "\n")
        for label, vec in zip(row_labels, np.asarray(matrix)):
            fh.write(",".join(str(x) for x in label) + "," +
                     ",".join("%.6g" % x for x in vec) + "\n")


README = """Evo 2 embedding results
=======================

Model {model}, layer(s) {layers}, embedding dimension {dim}.
Each sequence was processed on its own; nothing is compared across sequences.

HOW THE EMBEDDINGS ARE MADE
---------------------------
Evo 2 reads DNA one base at a time. A forward pass gives, at the chosen layer, one
vector of {dim} numbers FOR EVERY BASE. That is the per-base embedding - the raw output.

  per-base      (length x {dim})   one vector per nucleotide, straight from the model
  per-residue   (n_codons x {dim}) the mean of the 3 per-base vectors of each codon
                                   (coding sequences only; reading frame offset {frame})
  per-sequence  ({dim},)           the mean of ALL per-base vectors of that sequence,
                                   i.e. numpy: per_base.mean(axis=0) - an unweighted
                                   arithmetic mean down the length of the sequence, so a
                                   228-base sequence averages 228 vectors into one.

Mean pooling is the usual way to turn a variable-length sequence into one fixed-size
vector. It discards position information, which is why the per-base matrix is kept too.

WHAT THIS RUN PRODUCED
----------------------
{table}

OTHER FILES
-----------
sequences.tsv              one row per input sequence: length, codons, mean log-likelihood,
                           status, and any notes about cleaning
run_info.json              model, layers, versions, GPU, timings

HOW THE ROWS AND COLUMNS ARE LAID OUT
-------------------------------------
In every .npz and .csv, a COLUMN is one embedding dimension (d0..d{last}). The ROW is:
  per sequence   one sequence   (embeddings_mean.npz: row order = its 'ids' key)
  per base       one nucleotide (row 0 = base 1)
  per residue    one codon      (row 0 = residue 1)
CSV files add label columns before d0: 'id' for per sequence, 'position' and 'base' for
per base, 'residue' and 'codon' for per residue.

Per sequence is the only level that stacks into one matrix, because every sequence gives
exactly one vector. The other levels keep one key per sequence, since sequences can
differ in length.

READING THEM IN PYTHON
----------------------
    import numpy as np
    z = np.load("per_sequence/<id>.npz")
    per_base = z["tokens|{layer0}"]      # (length, {dim})
    per_seq  = z["mean|{layer0}"]        # ({dim},)
    assert np.allclose(per_base.astype("float32").mean(axis=0), per_seq, atol=1e-2)
"""


def output_rows(layers, dim, n_sequences, lengths=(), codons=(), pool=("mean",),
                csv=("mean",), loglik=True, per_file=True):
    """Describe what a run produced, one dict per output level.

    Shapes are the real ones where they can be known: a single number when every
    sequence has the same length, the word 'length' when they differ. Levels that were
    not produced are left out, so the table always matches the folder it describes.
    """
    def _n(values, word):
        u = sorted(set(int(v) for v in values if str(v).strip() not in ("", "0")))
        return str(u[0]) if len(u) == 1 else word

    L, C = _n(lengths, "length"), _n(codons, "n_codons")
    NONE = "not written for this run"
    keys = lambda pre: ", ".join("%s|%s" % (pre, ln) for ln in layers)
    one_layer = layers[0] if layers else "layer"
    rows = []
    if "mean" in pool:
        rows.append({"level": "Per sequence", "shape": "(%s,)" % dim,
                     "key": keys("mean") if per_file else "-",
                     "combined": "embeddings_mean.npz -> (%d, %s)" % (n_sequences, dim),
                     "csv": ("embeddings_mean_%s.csv" % _safe(one_layer)
                             if "mean" in csv else NONE)})
    if "tokens" in pool:
        rows.append({"level": "Per base", "shape": "(%s, %s)" % (L, dim),
                     "key": keys("tokens") if per_file else "-",
                     "combined": "embeddings_tokens.npz",
                     "csv": ("csv/<id>_%s_per_base.csv" % _safe(one_layer)
                             if "base" in csv else NONE)})
    if "codon" in pool:
        rows.append({"level": "Per residue", "shape": "(%s, %s)" % (C, dim),
                     "key": keys("codon") if per_file else "-",
                     "combined": "embeddings_codon.npz",
                     "csv": ("csv/<id>_%s_per_residue.csv" % _safe(one_layer)
                             if "residue" in csv else NONE)})
    if loglik:
        rows.append({"level": "Log-likelihood per base", "shape": "(%s,)" % L,
                     "key": "logprob_per_base" if per_file else "-",
                     "combined": "logprob_per_base.npz", "csv": "-"})
    if per_file:
        rows.append({"level": "Cleaned DNA string", "shape": "text", "key": "sequence",
                     "combined": "-", "csv": "-"})
    return rows


def output_text(rows, width=78):
    """The same table as plain text. A 5-column table would run to ~150 characters, so
    each level becomes a short block instead - same fields, readable in a text file."""
    label = {"shape": "shape", "key": "key in per_sequence/<id>.npz",
             "combined": "combined file", "csv": "readable CSV"}
    out = []
    for r in rows:
        out.append(r["level"].upper())
        for f in ("shape", "key", "combined", "csv"):
            if r[f] and r[f] != "-":
                out.append("    %-28s %s" % (label[f], r[f]))
        out.append("")
    out.append("Each level above is the same numbers in up to three places: in that")
    out.append("sequence's own file, in the file holding every sequence at that level,")
    out.append("and as CSV.")
    return "\n".join(out)


def run(args):
    import numpy as np
    import torch

    t0 = time.time()
    os.makedirs(args.out, exist_ok=True)
    with open(args.fasta, encoding="utf-8", errors="replace") as fh:
        records = clean_sequences(read_fasta(fh.read()))
    todo = [r for r in records if not r["skip"]]
    print("sequences: %d (%d to embed, %d skipped)"
          % (len(records), len(todo), len(records) - len(todo)), flush=True)
    for r in records:
        for w in r["warnings"]:
            print("  note: %s: %s" % (r["id"], w), flush=True)
    if not todo:
        raise SystemExit("Nothing to embed.")

    gpu = _gpu_info(torch)
    print("gpu: %s" % (gpu or "NONE - running on CPU (very slow; fine only for tests)"),
          flush=True)
    note = ensure_libcuda() if gpu else None
    if note:
        print("cuda: %s" % note, flush=True)
    if MODELS.get(args.model, {}).get("needs_fp8") and gpu and \
            tuple(int(x) for x in gpu["compute_capability"].split(".")) < (8, 9):
        print("WARNING: %s needs FP8 (compute capability 8.9+); this GPU is %s. Expect "
              "an error or inaccurate output - use a 7B model here."
              % (args.model, gpu["compute_capability"]), flush=True)

    print("loading %s ..." % args.model, flush=True)
    model = load_model(args.model, args.checkpoint)
    check_layers(model, args.layers)
    print("model loaded in %.0f s" % (time.time() - t0), flush=True)

    seq_by_id = {r["id"]: r["seq"] for r in records}
    pooled = {ln: [] for ln in args.layers}
    tokens, codons, logprobs = {}, {}, {}
    per_seq_dir = os.path.join(args.out, "per_sequence")
    if args.per_file:
        os.makedirs(per_seq_dir, exist_ok=True)
    ok_ids, rows = [], []
    for k, r in enumerate(records, 1):
        row = {"id": r["id"], "length": len(r["seq"]), "codons": 0, "chunks": 0,
               "loglik": "", "status": "skipped", "notes": "; ".join(r["warnings"])}
        rows.append(row)
        if r["skip"]:
            continue
        chunk, t1 = args.chunk, time.time()
        while True:
            try:
                emb, n_chunks, lp = embed_one(model, torch, r["seq"], args.layers, chunk,
                                              not args.no_loglik)
                break
            except torch.cuda.OutOfMemoryError:
                torch.cuda.empty_cache()
                new = (chunk if chunk else len(r["seq"])) // 2
                if new < args.min_chunk:
                    emb = None
                    break
                print("  %s: out of GPU memory at chunk %s; retrying with %d"
                      % (r["id"], chunk or "whole", new), flush=True)
                chunk = new
        if emb is None:
            row["status"] = "failed: out of GPU memory even at chunk %d" % args.min_chunk
            print("  [%d/%d] %s FAILED (out of memory)" % (k, len(records), r["id"]), flush=True)
            continue
        store = np.float16 if args.token_dtype == "float16" else np.float32
        one = {}
        if lp is not None:
            ll = float(np.nanmean(lp)) if np.isfinite(lp).any() else float("nan")
            row["loglik"] = round(ll, 4)
            one["logprob_per_base"] = lp.astype(np.float32)
            logprobs[r["id"]] = lp.astype(np.float32)
        for ln in args.layers:
            if "mean" in args.pool:
                v = emb[ln].mean(axis=0).astype(np.float32)
                pooled[ln].append(v)
                one["mean|" + ln] = v
            if "tokens" in args.pool:
                a = emb[ln].astype(store)
                tokens["%s|%s" % (r["id"], ln)] = a
                one["tokens|" + ln] = a
            if "codon" in args.pool:
                c, dropped = codon_pool(emb[ln], args.frame)
                c = c.astype(store)
                codons["%s|%s" % (r["id"], ln)] = c
                one["codon|" + ln] = c
                row["codons"] = int(c.shape[0])
                if dropped and ln == args.layers[0]:
                    row["notes"] = ("; ".join(x for x in [row["notes"], "%d base(s) outside "
                                    "complete codons ignored for per-codon output" % dropped]
                                    if x))
        if args.per_file:
            np.savez(os.path.join(per_seq_dir, "%s.npz" % _safe(r["id"])),
                     sequence=np.array(r["seq"]), **one)
        ok_ids.append(r["id"])
        row.update(chunks=n_chunks, status="ok")
        print("  [%d/%d] %s  %d bp  %d chunk(s)  %.1f s"
              % (k, len(records), r["id"], len(r["seq"]), n_chunks, time.time() - t1), flush=True)

    files = []
    if "mean" in args.pool and ok_ids:
        mats = {ln: np.vstack(pooled[ln]).astype(np.float32) for ln in args.layers}
        np.savez(os.path.join(args.out, "embeddings_mean.npz"), ids=np.array(ok_ids),
                 **{_safe(ln): m for ln, m in mats.items()})
        files.append("embeddings_mean.npz")
        for ln, m in (mats.items() if "mean" in args.csv else ()):
            fn = "embeddings_mean_%s.csv" % _safe(ln)
            with open(os.path.join(args.out, fn), "w", encoding="utf-8", newline="\n") as fh:
                fh.write("id," + ",".join("d%d" % i for i in range(m.shape[1])) + "\n")
                for rid, vec in zip(ok_ids, m):
                    fh.write(rid + "," + ",".join("%.6g" % x for x in vec) + "\n")
            files.append(fn)
    if "tokens" in args.pool and tokens:
        np.savez(os.path.join(args.out, "embeddings_tokens.npz"), **tokens)
        files.append("embeddings_tokens.npz")
    csv_dir = os.path.join(args.out, "csv")
    n_csv = 0
    for want, pool_key, store, kind in (("base", "tokens", tokens, "per_base"),
                                        ("residue", "codon", codons, "per_residue")):
        if want not in args.csv or pool_key not in args.pool or not store:
            continue
        os.makedirs(csv_dir, exist_ok=True)
        for key, arr in store.items():
            sid, ln = key.rsplit("|", 1)
            seq = seq_by_id.get(sid, "")
            if kind == "per_base":
                labels = [(i + 1, seq[i] if i < len(seq) else "?") for i in range(len(arr))]
                header = ["position", "base"]
            else:
                off = args.frame
                labels = [(i + 1, seq[off + 3 * i:off + 3 * i + 3]) for i in range(len(arr))]
                header = ["residue", "codon"]
            _write_matrix_csv(os.path.join(csv_dir, "%s_%s_%s.csv"
                                           % (_safe(sid), _safe(ln), kind)),
                              arr.astype(np.float32), labels, header)
            n_csv += 1
    if n_csv:
        files.append("csv/ (%d file(s))" % n_csv)
    if "codon" in args.pool and codons:
        np.savez(os.path.join(args.out, "embeddings_codon.npz"), **codons)
        files.append("embeddings_codon.npz")
    if logprobs:
        np.savez(os.path.join(args.out, "logprob_per_base.npz"), **logprobs)
        files.append("logprob_per_base.npz")
    if args.per_file and ok_ids:
        files.append("per_sequence/ (%d file(s), one per sequence)" % len(ok_ids))

    with open(os.path.join(args.out, "sequences.tsv"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("id\tlength\tcodons\tchunks\tmean_loglik\tstatus\tnotes\n")
        for row in rows:
            fh.write("%(id)s\t%(length)d\t%(codons)d\t%(chunks)d\t%(loglik)s\t%(status)s"
                     "\t%(notes)s\n" % row)
    files.append("sequences.tsv")

    dim = int(pooled[args.layers[0]][0].shape[0]) if (ok_ids and "mean" in args.pool) else (
        int(next(iter(tokens.values())).shape[1]) if tokens else 0)
    with open(os.path.join(args.out, "README.txt"), "w", encoding="utf-8",
              newline="\n") as fh:
        ok_rows = [r for r in rows if r["status"] == "ok"]
        table = output_text(output_rows(
            args.layers, dim, len(ok_ids), [r["length"] for r in ok_rows],
            [r["codons"] for r in ok_rows], args.pool, args.csv,
            loglik=bool(logprobs), per_file=bool(args.per_file)))
        fh.write(README.format(model=args.model, layers=", ".join(args.layers), dim=dim,
                               last=max(dim - 1, 0), frame=args.frame,
                               layer0=args.layers[0], table=table))
    files.append("README.txt")

    info = {
        "model": args.model, "checkpoint": args.checkpoint, "layers": args.layers,
        "pooling": args.pool, "csv": args.csv, "frame": args.frame,
        "per_file": bool(args.per_file),
        "chunk": args.chunk, "token_dtype": args.token_dtype,
        "fasta": os.path.abspath(args.fasta), "n_sequences": len(records),
        "n_embedded": len(ok_ids), "embedding_dim": int(pooled[args.layers[0]][0].shape[0])
        if ok_ids and "mean" in args.pool else None,
        "gpu": gpu, "seconds": round(time.time() - t0, 1),
        "versions": {"python": sys.version.split()[0], "torch": torch.__version__,
                     "numpy": np.__version__, "evo2": _version("evo2")},
        "slurm_job_id": os.environ.get("SLURM_JOB_ID"),
        "files": files + ["run_info.json"],
    }
    with open(os.path.join(args.out, "run_info.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    print("done: %d/%d embedded in %.0f s -> %s"
          % (len(ok_ids), len(records), info["seconds"], os.path.abspath(args.out)), flush=True)
    return 0 if len(ok_ids) == len(todo) else 3


def _version(pkg):
    try:
        from importlib.metadata import version
        return version(pkg)
    except Exception:
        return None


def check(args):
    """Environment test for the 'Test environment' button: no FASTA needed."""
    ok = True
    print("python  :", sys.version.split()[0], sys.executable)
    try:
        import torch
        print("torch   :", torch.__version__, "| CUDA build", torch.version.cuda)
        gpu = _gpu_info(torch)
        print("gpu     :", gpu or "NONE VISIBLE")
        ok &= gpu is not None
        note = ensure_libcuda() if gpu else None
        if note:
            print("cuda    :", note)
    except Exception as e:
        print("torch   : FAILED -", e); return 1
    try:
        import evo2  # noqa: F401
        print("evo2    :", _version("evo2") or "imported")
    except Exception as e:
        print("evo2    : FAILED -", e); return 1
    print("HF_HOME :", os.environ.get("HF_HOME", "(not set - default ~/.cache/huggingface)"))
    print("offline :", os.environ.get("HF_HUB_OFFLINE", "0"))
    if args.load_model:
        t = time.time()
        try:
            model = load_model(args.model, args.checkpoint)
            check_layers(model, args.layers)
            emb, _n, _lp = embed_one(model, torch, "ACGT" * 16, args.layers, 0, False)
            print("model   : %s loaded and ran in %.0f s; layer %s -> dim %d"
                  % (args.model, time.time() - t, args.layers[0], emb[args.layers[0]].shape[1]))
        except SystemExit:
            raise
        except Exception as e:
            print("model   : FAILED -", type(e).__name__, e)
            return 1
    print("CHECK OK" if ok else "CHECK INCOMPLETE (no GPU)")
    return 0 if ok else 2


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--fasta", help="input FASTA file")
    ap.add_argument("--out", default="results", help="output folder (default: results)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="Evo 2 checkpoint name")
    ap.add_argument("--checkpoint", default=None,
                    help="path to a local .pt weights file (else the Hugging Face cache)")
    ap.add_argument("--layers", nargs="+", default=[DEFAULT_LAYER])
    ap.add_argument("--pool", nargs="+", choices=["mean", "tokens", "codon"],
                    default=["mean", "tokens"],
                    help="mean = one vector per sequence; tokens = one per base; "
                         "codon = one per codon (per residue), for coding sequences")
    ap.add_argument("--frame", type=int, default=0, choices=[0, 1, 2],
                    help="0-based offset of the first complete codon (default 0)")
    ap.add_argument("--csv", nargs="*", choices=["mean", "base", "residue"],
                    default=["mean"],
                    help="which outputs to also write as readable CSV (default: mean). "
                         "'base' and 'residue' write one file per sequence under csv/")
    ap.add_argument("--no-loglik", action="store_true",
                    help="skip the per-base log-likelihood (it is nearly free, so normally on)")
    ap.add_argument("--per-file", action="store_true",
                    help="also write per_sequence/<id>.npz, one file per sequence")
    ap.add_argument("--chunk", type=int, default=8192,
                    help="max bases per forward pass; 0 = whole sequence (default 8192)")
    ap.add_argument("--min-chunk", type=int, default=512,
                    help="smallest chunk tried after out-of-memory retries")
    ap.add_argument("--token-dtype", choices=["float16", "float32"], default="float16",
                    help="storage type for per-base embeddings (float16 halves the size)")
    ap.add_argument("--check", action="store_true", help="test the environment and exit")
    ap.add_argument("--load-model", action="store_true",
                    help="with --check: also load the weights and run a tiny sequence")
    args = ap.parse_args(argv)
    if args.check:
        return check(args)
    if not args.fasta:
        ap.error("--fasta is required (or use --check)")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
