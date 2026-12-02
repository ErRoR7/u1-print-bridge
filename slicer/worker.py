#!/usr/bin/env python3
"""Slicer worker for the U1 print bridge.

Standalone: stdlib + sqlite3 only. Shares the jobs DB with the backend via the
DATA_DIR volume. Every 3s it atomically claims one job in `slicing` status and:

1. Builds 4 filament JSONs from the stock U1 filament profile template,
   overriding filament_colour from the job plan's spool colors (material
   matched to a stock template when one exists, else PLA). When the job
   carries a first_layer_temp override, nozzle_temperature_initial_layer is
   patched in all four (it is a filament key, not a process key).
2. Builds the process profile for the job: the quality preset, plus the
   supports mode and any per-job slicer overrides (brim, first-layer,
   top-layer, infill, walls, seam) patched into a job-dir copy of the
   profile -- the shared profile on disk is never mutated.
3. Runs the upstream OrcaSlicer CLI headless under xvfb:
     xvfb-run -a /opt/orca/squashfs-root/AppRun --slice <plate+1>
       --load-settings "<machine>;<process>"
       --load-filaments "<f0>;<f1>;<f2>;<f3>"
       --outputdir <jobdir> <input.3mf>
4. When the job has the first-layer check on, inserts M400 + PAUSE just
   before the second ";LAYER_CHANGE" marker so the print stops after layer
   1; the backend monitor then snapshots the bed and alerts via ntfy, and
   the print resumes only when the user taps Resume in the bridge.
5. Parses time/filament estimates from CLI stdout + gcode comments
   (tolerant regexes; null when absent).
6. On success -> status='uploading' (+gcode_path, estimates_json).
   On CLI crash (SIGSEGV / nonzero exit with extruder/config errors) ->
   rebuild a minimal 3MF and retry ONCE -> still failing -> status='failed'
   with the captured log. The claim is always released.

The input 3MF is otherwise passed to the slicer UNMODIFIED: palette slot N
maps positionally to toolhead TN (see backend/threedmf.py), so no paint data
is ever rewritten.

Env:
  DATA_DIR=/data  ORCA_BIN=/opt/orca/squashfs-root/AppRun
  ORCA_MACHINE_PROFILE=/opt/orca/profiles/machine.json
  ORCA_PROCESS_PROFILE=/opt/orca/profiles/process.json
  ORCA_FILAMENT_DIR=/opt/orca/profiles   (filament_<MATERIAL>.json templates)
"""
from __future__ import annotations

import base64
import glob
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("u1-slicer")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "jobs.db"
ORCA_BIN = os.environ.get("ORCA_BIN", "/opt/orca/squashfs-root/AppRun")
ORCA_DATADIR = os.environ.get("ORCA_DATADIR", "/opt/orca/datadir")
MACHINE_PROFILE = os.environ.get("ORCA_MACHINE_PROFILE", "/opt/orca/profiles/machine.json")
PROCESS_PROFILE = os.environ.get("ORCA_PROCESS_PROFILE", "/opt/orca/profiles/process.json")
FILAMENT_DIR = Path(os.environ.get("ORCA_FILAMENT_DIR", "/opt/orca/profiles"))

# Quality presets, flattened at Docker build time (see slicer/Dockerfile).
PROCESS_PROFILES = {
    "draft": str(FILAMENT_DIR / "process_draft.json"),
    "standard": str(FILAMENT_DIR / "process_standard.json"),
    "fine": str(FILAMENT_DIR / "process_fine.json"),
    "extrafine": str(FILAMENT_DIR / "process_extrafine.json"),
}


def process_profile_for(quality: str | None) -> str:
    """Process profile path for a quality key; falls back to the default."""
    p = PROCESS_PROFILES.get((quality or "standard").lower())
    if p and Path(p).is_file():
        return p
    return PROCESS_PROFILE


SUPPORTS_MODES = ("model", "on", "off", "organic")

# Per-job slicer overrides (v1.0.18). API key -> (OrcaSlicer process-profile
# key, value formatter). Keys verified against the upstream Snapmaker U1
# process profiles + OrcaSlicer v2.4.2 PrintConfig.cpp:
#   brim_type: enum auto_brim/brim_ears/painted/outer_only/inner_only/
#     outer_and_inner/no_brim (default auto_brim; key absent from the U1
#     profile, so the slicer default applies unless patched here).
#   brim_width, initial_layer_print_height ("first layer height"),
#   initial_layer_speed ("first layer speed"), ironing_type ("no ironing" /
#   "top" / "topmost" / "solid"), top_shell_layers, top_surface_pattern,
#   sparse_infill_density (percent string, e.g. "25%"), sparse_infill_pattern,
#   wall_loops, seam_position ("nearest"/"aligned"/"aligned_back"/"back"/
#   "random"). All process-profile values are strings in the JSON.
#   first_layer_temp is NOT a process key -- it is a FILAMENT key
#   (nozzle_temperature_initial_layer, a per-extruder list of strings) and is
#   patched into the per-job filament profiles by build_filament_profiles().
OVERRIDE_TO_ORCA = {
    "brim_type": ("brim_type", str),
    "brim_width": ("brim_width", str),
    "first_layer_height": ("initial_layer_print_height", str),
    "first_layer_speed": ("initial_layer_speed", str),
    "ironing": ("ironing_type", lambda v: "top" if v else "no ironing"),
    "top_shell_layers": ("top_shell_layers", str),
    "top_surface_pattern": ("top_surface_pattern", str),
    "infill_density": ("sparse_infill_density", lambda v: f"{v}%"),
    "infill_pattern": ("sparse_infill_pattern", str),
    "wall_loops": ("wall_loops", str),
    "seam_position": ("seam_position", str),
}

# First-layer check: OrcaSlicer emits one ";LAYER_CHANGE" comment line at the
# start of every layer block (GCode.cpp process_layer, reserved tag verified
# in GCodeProcessor.cpp: "LAYER_CHANGE"), first layer included. The pause
# goes immediately before the SECOND marker, i.e. once layer 1 is done.
LAYER_CHANGE_MARKER = ";LAYER_CHANGE"


def process_profile_with_overrides(job_dir: Path, quality: str | None,
                                   supports_mode: str | None = None,
                                   overrides: dict | None = None) -> str:
    """Return the process profile path, applying supports + per-job overrides.

    mode "model" (default) and an empty overrides dict leave the shared
    profile untouched. Otherwise the profile is copied into the job dir with
    the patches applied, so the shared profile on disk is never mutated.
    Unknown override keys are ignored (the API validates; this is belt and
    braces for jobs created by older code paths).
    """
    base = process_profile_for(quality)
    mode = (supports_mode or "model").lower()
    patches: dict[str, str] = {}
    if mode in SUPPORTS_MODES and mode != "model":
        if mode == "organic":
            patches["enable_support"] = "1"
            patches["support_type"] = "tree(auto)"
        else:
            patches["enable_support"] = "1" if mode == "on" else "0"
    for key, value in (overrides or {}).items():
        mapping = OVERRIDE_TO_ORCA.get(key)
        if mapping is None:
            continue
        orca_key, fmt = mapping
        try:
            patches[orca_key] = fmt(value)
        except Exception:
            continue
    if not patches:
        return base
    try:
        data = json.loads(Path(base).read_text())
    except Exception as exc:
        raise RuntimeError(f"could not read process profile {base}: {exc}") from exc
    data.update(patches)
    out = job_dir / "process_overrides.json"
    out.write_text(json.dumps(data, indent=2))
    return str(out)


def process_profile_with_supports(job_dir: Path, quality: str | None,
                                  supports_mode: str | None) -> str:
    """Backwards-compatible wrapper: supports override only."""
    return process_profile_with_overrides(job_dir, quality, supports_mode, None)
OWNER = f"slicer-{os.getpid()}"

LOG_CAP = 300


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _append_log(conn: sqlite3.Connection, job_id: str, level: str, msg: str) -> None:
    row = conn.execute("SELECT log_json FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return
    try:
        entries = json.loads(row["log_json"] or "[]")
    except (json.JSONDecodeError, TypeError):
        entries = []
    entries.append({"ts": _now(), "level": level, "msg": msg})
    entries = entries[-LOG_CAP:]
    conn.execute(
        "UPDATE jobs SET log_json=?, updated_at=? WHERE id=?",
        (json.dumps(entries), _now(), job_id),
    )
    conn.commit()


_JOB_COLUMNS = frozenset({
    "status", "claimed_by", "updated_at", "input_path", "gcode_path",
    "estimates_json", "error", "error_code", "log_json",
})


def _set(conn: sqlite3.Connection, job_id: str, **fields) -> None:
    bad = set(fields) - _JOB_COLUMNS
    if bad:
        raise ValueError(f"unknown job column(s): {sorted(bad)}")
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))
    conn.commit()


def _claim_next(conn: sqlite3.Connection) -> str | None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id FROM jobs WHERE status='slicing' AND claimed_by IS NULL"
            " ORDER BY created_at LIMIT 1"
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return None
        cur = conn.execute(
            "UPDATE jobs SET claimed_by=?, updated_at=? WHERE id=? AND claimed_by IS NULL",
            (OWNER, _now(), row["id"]),
        )
        conn.execute("COMMIT")
        return row["id"] if cur.rowcount == 1 else None
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ------------------------------------------------------- filament profiles

def _template_for(material: str | None) -> dict:
    """Stock filament template, matched by material, else PLA."""
    mat = (material or "PLA").upper().replace(" ", "")
    for name in (f"filament_{mat}.json", "filament_PLA.json"):
        p = FILAMENT_DIR / name
        if p.is_file():
            return json.loads(p.read_text())
    raise FileNotFoundError(f"no filament template in {FILAMENT_DIR} (tried {mat}, PLA)")


def _normalize_hex6(value: str | None) -> str:
    v = (value or "").strip().lstrip("#").upper()
    if len(v) == 8:
        v = v[:6]
    return v if re.fullmatch(r"[0-9A-F]{6}", v) else "808080"


def build_filament_profiles(job_dir: Path, plan: list[dict], slot_spools: dict,
                            first_layer_temp: float | int | None = None) -> list[str]:
    """Write 4 filament JSONs (one per toolhead T0..T3). Returns paths.

    first_layer_temp (v1.0.18): first-layer nozzle temperature is a FILAMENT
    key (nozzle_temperature_initial_layer, a per-extruder list of strings --
    verified in the upstream Snapmaker PLA @U1 profile, ["220"]), so it is
    patched here, not in the process profile. Applied to all four toolheads:
    the first layer may print from any of them on a multi-color job.

    slot_spools is kept for call compatibility but no longer gates the
    live spool data: the plan entries carry the spool snapshot refreshed
    from the printer at confirm time, and gating on the mapping meant the
    snapshot was ignored whenever the mapping was empty (which was always
    -- the frontend sends {}), so profiles silently fell back to the
    model's required color/material instead of what is actually loaded.
    """
    paths = []
    for slot in range(4):
        entry = next((e for e in plan if e.get("slot") == slot), None)
        spool = (entry or {}).get("spool") or None
        material = (spool or {}).get("material") or (entry or {}).get("required_material")
        color = (spool or {}).get("color_hex") or (entry or {}).get("required_hex")
        tpl = _template_for(material)
        tpl = dict(tpl)
        tpl["filament_colour"] = ["#" + _normalize_hex6(color)]
        if first_layer_temp is not None:
            tpl["nozzle_temperature_initial_layer"] = [str(first_layer_temp)]
        base_id = tpl.get("filament_settings_id") or tpl.get("name") or "filament"
        tpl["filament_settings_id"] = f"{base_id}_T{slot}"
        tpl["name"] = f"U1 Bridge T{slot} {(material or 'PLA')}"
        out = job_dir / f"filament_T{slot}.json"
        out.write_text(json.dumps(tpl, indent=2))
        paths.append(str(out))
    return paths


def insert_first_layer_pause(gcode_path: Path) -> bool:
    """Insert M400 + PAUSE just before the second ";LAYER_CHANGE" marker,
    i.e. once the first layer is fully printed. Returns True when inserted.

    Returns False for a single-layer print (only one marker): there is no
    layer 2 to pause before, so the check is meaningless. Raises
    RuntimeError when no layer markers are found at all -- the G-code is
    not OrcaSlicer output as expected, and silently skipping a check the
    user explicitly asked for would be worse than failing loudly.
    """
    text = gcode_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    markers = [i for i, ln in enumerate(lines) if ln.rstrip("\r\n") == LAYER_CHANGE_MARKER]
    if not markers:
        raise RuntimeError(
            "first-layer check requested but no ';LAYER_CHANGE' markers found in "
            "the sliced G-code; the slicer output format may have changed")
    if len(markers) < 2:
        return False  # single-layer print: nothing to pause after
    pause_block = (
        "; first-layer check (bridge): pause after layer 1\n"
        "M400\n"
        "PAUSE\n"
    )
    idx = markers[1]
    lines.insert(idx, pause_block)
    gcode_path.write_text("".join(lines), encoding="utf-8")
    return True


# ------------------------------------------------------------- estimates

_TIME_RE = re.compile(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+(?:\.\d+)?)\s*s)?", re.I)


def _parse_hms(text: str) -> float | None:
    m = _TIME_RE.search(text)
    if not m or not m.group(0).strip():
        return None
    h, mi, s = m.group(1), m.group(2), m.group(3)
    if not (h or mi or s):
        return None
    return int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)


def parse_estimates(stdout: str, gcode_path: Path | None) -> dict:
    """Tolerant time/filament parsing. Fields are None when not found."""
    time_s: float | None = None
    filament_g: float | None = None
    by_tool: dict | None = None

    text = stdout or ""
    comments: list[str] = []
    if gcode_path and gcode_path.is_file():
        # OrcaSlicer puts summary comments (notably the time estimate) in the
        # footer, so scan the head AND the tail of the file.
        from collections import deque
        with gcode_path.open("r", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= 4000:
                    break
                if line.startswith(";"):
                    comments.append(line)
        with gcode_path.open("r", errors="replace") as fh:
            for line in deque(fh, maxlen=4000):
                if line.startswith(";"):
                    comments.append(line)
        text += "\n" + "\n".join(comments)

    m = re.search(r"filament used \[g\]\s*=\s*([\d.,\s]+)", text, re.I)
    if m:
        vals = [float(v) for v in re.findall(r"[\d.]+", m.group(1))]
        if vals:
            filament_g = round(sum(vals), 2)
            if len(vals) > 1:
                by_tool = {f"T{i}": round(v, 2) for i, v in enumerate(vals)}
    if filament_g is None:
        m = re.search(r"filament[^\n:]*?[:=]\s*([\d.]+)\s*g\b", text, re.I)
        if m:
            filament_g = round(float(m.group(1)), 2)

    for pat in (
        r"estimated printing time[^\n=]*=\s*([0-9hms\s.]+)",
        r"total estimated time\s*:\s*([0-9hms\s.]+)",
        r"model printing time\s*:\s*([0-9hms\s.]+)",
        r"print(?:ing)? time[^\n:]*[:=]\s*([0-9hms\s.]+)",
    ):
        m = re.search(pat, text, re.I)
        if m:
            time_s = _parse_hms(m.group(1))
            if time_s:
                break

    return {"time_s": time_s, "filament_g": filament_g, "filament_g_by_tool": by_tool}


# ------------------------------------------------------- 3MF sanitization
#
# Upstream OrcaSlicer 2.4.0 CLI has two hard bugs with foreign 3MFs:
# 1. The presence of <metadata name="Application"> in 3D/3dmodel.model +
#    --load-settings/--load-filaments => SIGSEGV (both fork and upstream).
#    Fix: strip ALL <metadata> elements from 3D/3dmodel.model. This also
#    neutralizes the "File Version X not supported" check (nothing to check).
# 2. A 3MF-embedded project_settings.config triggers -16/-17 printer/process
#    compat checks that cannot pass for foreign (Bambu) 3MFs. Fix: drop
#    project_settings.config entirely; our --load-settings/--load-filaments
#    supply the U1 config (they override 3MF settings per CLI help).
#
# What we keep: geometry + paint data (3D/), package rels, per-object extruder
# mapping (Metadata/model_settings.config), plate defs. The paint survives in
# the triangle attributes; the CLI maps it to our loaded filaments.
#
# Hardening (v1.0.26): the metadata strip parses the model XML and removes
# <metadata> elements by name -- the old regex pair only matched one exact
# attribute shape, so a writer that reordered attributes or added one before
# "name" kept its Application stamp through "sanitization". The rebuild also
# guards the archive as a whole: the per-member cap in _read_zip_member
# stops one huge member, but nothing stopped thousands of just-under-the-cap
# members, traversal member names that pass the keep-prefix check
# ("3D/../../x"), or duplicate members. All three are rejected here.

_KEEP_PREFIXES = ("3D/", "_rels/")
_KEEP_EXACT = {"[Content_Types].xml"}
# Aggregate caps for the sanitized rebuild (kept members, decompressed).
MAX_3MF_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_3MF_MEMBERS = 4096


def _check_member_name(name: str) -> None:
    """Reject an archive member name that is not a safe relative path."""
    if (not name or "\\" in name or name.startswith("/")
            or re.match(r"^[A-Za-z]:", name)
            or any(part == ".." for part in name.split("/"))):
        raise ValueError(f"3MF member name {name!r} is not a safe relative path")


def _strip_model_metadata(content: bytes) -> bytes:
    """Remove every <metadata> element from a .model document, however the
    writer shaped it (attribute order, quoting, extra attributes)."""
    root = _parse_model_xml(content)
    for parent in list(root.iter()):
        for child in list(parent):
            if _local(child.tag) == "metadata":
                parent.remove(child)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def sanitize_3mf(src: Path, dest: Path) -> None:
    """Rebuild a 3MF safe for headless slicing.

    Strips <metadata> elements from every kept .model document (Application
    version stamp = CLI segfault trigger) and drops
    Metadata/project_settings.config (foreign printer compat checks). Keeps
    geometry, paint attributes, model_settings.config (extruder mapping),
    and plate JSONs. Raises ValueError on unsafe member names, duplicate
    members, or an archive over the aggregate size/member caps -- the
    caller fails the job rather than slicing the original (fail closed).
    """
    with zipfile.ZipFile(src) as zin:
        kept: list[zipfile.ZipInfo] = []
        seen: set[str] = set()
        total = 0
        for info in zin.infolist():
            n = info.filename
            if n == "Metadata/project_settings.config":
                continue
            keep = (
                n in _KEEP_EXACT
                or n.startswith(_KEEP_PREFIXES)
                or n == "Metadata/model_settings.config"
                or re.fullmatch(r"Metadata/plate_\d+\.json", n)
            )
            if not keep:
                continue
            _check_member_name(n)
            if n in seen:
                raise ValueError(f"3MF contains duplicate member {n!r}")
            seen.add(n)
            if len(seen) > MAX_3MF_MEMBERS:
                raise ValueError(
                    f"3MF has over {MAX_3MF_MEMBERS} members -- refusing to unpack it.")
            total += info.file_size
            if total > MAX_3MF_TOTAL_BYTES:
                raise ValueError(
                    f"3MF kept members decompress to over "
                    f"{MAX_3MF_TOTAL_BYTES // (1024 * 1024)} MB -- refusing to unpack it.")
            kept.append(info)
        actual_total = 0
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in kept:
                n = info.filename
                remaining = MAX_3MF_TOTAL_BYTES - actual_total
                content = _read_zip_member(
                    zin, n, max_bytes=min(MAX_ZIP_MEMBER_BYTES, max(0, remaining)))
                actual_total += len(content)
                if actual_total > MAX_3MF_TOTAL_BYTES:
                    raise ValueError(
                        f"3MF kept members decompress to over "
                        f"{MAX_3MF_TOTAL_BYTES // (1024 * 1024)} MB -- refusing to unpack it.")
                if n.startswith("3D/") and n.endswith(".model"):
                    content = _strip_model_metadata(content)
                zout.writestr(n, content)


def build_minimal_3mf(src: Path, dest: Path) -> None:
    """Legacy alias: minimal rebuild is now the standard sanitize step."""
    sanitize_3mf(src, dest)


# ------------------------------------------------------- G-code thumbnails
#
# OrcaSlicer's headless CLI never embeds thumbnail blocks: the preview
# renderer only runs in the GUI path, so CLI-sliced G-code has no
# "; thumbnail begin" comments. Consequence: Fluidd shows no file preview
# and the U1 screen falls back to its built-in placeholder (a rabbit).
# Fix: lift the best thumbnail PNG/JPG out of the original 3MF *before*
# sanitizing, then splice standard thumbnail blocks into the sliced G-code.
#
# Two hard-won details (Oct 2026):
# 1. Moonraker's metadata parser checks the header size against the length
#    of the BASE64 STRING (len("".join(b64 lines))), not the decoded byte
#    size. Writing len(png_bytes) makes every block fail the size check and
#    get silently skipped -- no thumbnails anywhere.
# 2. The Snapmaker U1 touchscreen does not use Moonraker's relative_path:
#    its file-selection screen looks for {basename}-96x96.png and its
#    Filament Setup screen looks for {basename}-300x300.png (mirrored by
#    PAXX's Moonraker patch into the root .thumbs dir). So we embed exactly
#    96x96 and 300x300 squares, not aspect-preserved sizes.

_THUMB_SIZES = (300, 96)
_THUMB_BEGIN_RE = re.compile(r"^; thumbnail begin", re.M)


_MAX_THUMB_BYTES = 25 * 1024 * 1024


def extract_3mf_thumbnail(src: Path) -> bytes | None:
    """Return the largest embedded PNG/JPG in a 3MF, or None if absent."""
    try:
        with zipfile.ZipFile(src) as z:
            imgs = [n for n in z.namelist()
                    if n.lower().endswith((".png", ".jpg", ".jpeg"))]
            if not imgs:
                return None
            best = max(imgs, key=lambda n: z.getinfo(n).file_size)
            return _read_zip_member(z, best, max_bytes=_MAX_THUMB_BYTES)
    except Exception:
        return None


def _render_thumbnail(img_bytes: bytes, size: int) -> tuple[int, int, bytes] | None:
    """Render an exact size x size PNG; return (w, h, png_bytes).

    The image is fitted inside the square and centered on a background
    sampled from its corners, so the declared WxH always matches the real
    dimensions and the U1 screen's 96x96 / 300x300 slots are hit exactly.
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    import io
    from collections import Counter
    # Guard against image decompression bombs in untrusted 3MF thumbnails.
    Image.MAX_IMAGE_PIXELS = 40_000_000
    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        corners = [im.getpixel((0, 0)), im.getpixel((w - 1, 0)),
                   im.getpixel((0, h - 1)), im.getpixel((w - 1, h - 1))]
        bg = Counter(corners).most_common(1)[0][0]
        sq = ImageOps.pad(im, (size, size), method=Image.LANCZOS, color=bg,
                          centering=(0.5, 0.5))
        buf = io.BytesIO()
        sq.save(buf, "PNG")
        return sq.width, sq.height, buf.getvalue()
    except Exception:
        return None


def embed_gcode_thumbnails(gcode_path: Path, img_bytes: bytes | None) -> bool:
    """Splice "; thumbnail begin/end" blocks into G-code. True if embedded."""
    if not img_bytes:
        return False
    blocks = []
    for size in _THUMB_SIZES:
        rendered = _render_thumbnail(img_bytes, size)
        if rendered is None:
            continue
        w, h, png = rendered
        b64 = base64.b64encode(png).decode("ascii")
        # NOTE: the size field must be the base64 *string* length --
        # Moonraker compares it against len("".join(b64 lines)).
        lines = [f"; thumbnail begin {w}x{h} {len(b64)}"]
        lines += ["; " + b64[i:i + 78] for i in range(0, len(b64), 78)]
        lines += ["; thumbnail end", ";"]
        blocks.append("\n".join(lines))
    if not blocks:
        return False
    text = gcode_path.read_text(encoding="utf-8", errors="replace")
    if _THUMB_BEGIN_RE.search(text):
        return False  # already has thumbnails; don't duplicate
    block = "\n".join(blocks) + "\n"
    marker = ";HEADER_BLOCK_END"
    idx = text.find(marker)
    if idx >= 0:
        eol = text.find("\n", idx) + 1
        text = text[:eol] + block + text[eol:]
    else:
        text = block + text
    gcode_path.write_text(text, encoding="utf-8")
    return True


# ------------------------------------------ color-preview point extraction
#
# The confirm screen shows a rendered preview of the sliced model in the
# *mapped* colors (palette slot -> chosen toolhead -> spool color). The
# slicer already resolved paint -> tools, so the ground truth is the G-code
# itself: parse extrusion moves per tool, decimate, and stash compact
# (x, y, z, tool) points. The API renders them on demand (isometric,
# numpy-vectorized) with whatever color mapping the user currently picked.

_PREVIEW_MAX_POINTS = 120_000
_GCODE_T_RE = re.compile(r"^T(\d+)\b")
_GCODE_COORD_RE = re.compile(r"\b([XYZE])(-?\d*\.?\d+)")


def _is_extrusion_move(s: str) -> bool:
    if len(s) < 2 or s[0] != "G" or s[1] not in "01":
        return False
    rest = s[2:]
    if rest and rest[0].isdigit():
        return False
    return "E" in rest


_REMAP_T_RE = re.compile(r"^T(\d+)\b(.*)$")
_REMAP_M104_RE = re.compile(r"^(M10[49]\b.*?)\bT(\d+)\b(.*)$")
_REMAP_EXTRUDE_RE = re.compile(r"^G[01]\b.*\bE(-?\d*\.?\d+)")


def remap_gcode_tools(gcode_path: Path, toolmap: dict[int, int]) -> bool:
    """Rewrite G-code tool selectors per the user's slot->toolhead mapping.

    The picker lets the user assign palette slot N to physical toolhead M,
    but Orca emits positional T-commands (slot N -> TN, which selects
    physical TN). Without a rewrite the printer would ignore the picks and
    always use the positional toolheads. toolmap: {slot: physical}.

    Also forces an explicit T-command before the first extrusion: Orca often
    omits it for the starting tool (assuming the printer's default T0), so
    without this the print would begin on the wrong head even when every
    explicit T-command is remapped.
    Returns True when any line changed.
    """
    remap = {int(k): int(v) for k, v in toolmap.items()}
    if not remap or all(k == v for k, v in remap.items()):
        return False
    try:
        text = gcode_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    changed = False
    out: list[str] = []
    current_tool = 0  # printer powers on / defaults to T0
    t_seen_before_first_extrusion = False
    first_extrusion_done = False
    for line in text.splitlines():
        code, sep, comment = line.partition(";")
        s = code.strip()
        m = _REMAP_T_RE.match(s)
        if m:
            old_t = int(m.group(1))
            if old_t in remap:
                s = f"T{remap[old_t]}" + m.group(2)
                line = s + (sep + comment if sep else "")
                changed = True
            current_tool = old_t
            if not first_extrusion_done:
                t_seen_before_first_extrusion = True
        else:
            m = _REMAP_M104_RE.match(s)
            if m:
                old_t = int(m.group(2))
                if old_t in remap:
                    s = f"{m.group(1)}T{remap[old_t]}" + m.group(3)
                    line = s + (sep + comment if sep else "")
                    changed = True
        # First extrusion with no prior T-command: pin the remapped tool.
        # Always explicit, so the start tool never depends on printer state.
        if not first_extrusion_done and _REMAP_EXTRUDE_RE.match(s):
            first_extrusion_done = True
            if not t_seen_before_first_extrusion:
                out.append(f"T{remap.get(current_tool, current_tool)} ; bridge: pin start tool")
                changed = True
        out.append(line)
    if changed:
        gcode_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return changed


def extract_preview_points(gcode_path: Path, dest: Path) -> bool:
    """Extract decimated (x, y, z, tool) extrusion points; save .npz.

    Two passes: count extrusion moves, then keep every k-th so the point
    budget holds for huge prints. Returns True when points were saved.
    """
    import numpy as np

    total = 0
    with gcode_path.open("r", errors="replace") as fh:
        for line in fh:
            if _is_extrusion_move(line.split(";", 1)[0].strip()):
                total += 1
    if total == 0:
        return False
    stride = max(1, total // _PREVIEW_MAX_POINTS)

    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    ts: list[int] = []
    x = y = z = 0.0
    tool = 0
    e = 0.0
    n = 0
    with gcode_path.open("r", errors="replace") as fh:
        for line in fh:
            s = line.split(";", 1)[0].strip()
            if not s:
                continue
            if s[0] == "T":
                m = _GCODE_T_RE.match(s)
                if m:
                    tool = int(m.group(1)) & 0xFF
                continue
            if s == "G92 E0" or s.startswith("G92 E0 "):
                e = 0.0
                continue
            if not _is_extrusion_move(s):
                if s.startswith("G0") or s.startswith("G1"):
                    m = re.search(r"\bZ(-?\d*\.?\d+)", s)
                    if m:
                        z = float(m.group(1))
                continue
            nx = ny = nz = ne = None
            for axis, val in _GCODE_COORD_RE.findall(s):
                fval = float(val)
                if axis == "X":
                    nx = fval
                elif axis == "Y":
                    ny = fval
                elif axis == "Z":
                    nz = fval
                else:
                    ne = fval
            extruding = ne is not None and ne > e + 1e-9
            if ne is not None:
                e = ne
            if nx is not None:
                x = nx
            if ny is not None:
                y = ny
            if nz is not None:
                z = nz
            if extruding and (nx is not None or ny is not None):
                if n % stride == 0:
                    xs.append(x)
                    ys.append(y)
                    zs.append(z)
                    ts.append(tool)
                n += 1
    if not xs:
        return False
    xyz = np.column_stack(
        [np.array(xs, dtype=np.float32), np.array(ys, dtype=np.float32),
         np.array(zs, dtype=np.float32)])
    np.savez_compressed(str(dest), xyz=xyz, tool=np.array(ts, dtype=np.uint8))
    return True


# ------------------------------------------------- 3MF scale + copies
#
# The Orca CLI has no --scale / --copies flags, so the bridge rewrites the
# 3MF before slicing:
# - scale_3mf: multiplies every vertex in 3D/*.model by (sx, sy, sz).
#   Paint data rides on triangle indices, so colors survive untouched.
# - arrange_copies: clones <build> <item> entries on a centered grid with
#   clearance, so one slice prints N copies. Raises ValueError with a
#   human-readable message when the copies don't fit the 270mm U1 bed.

_BED_X = _BED_Y = _BED_Z = 270.0
_COPY_GAP = 8.0  # mm clearance between copies on the bed

# Largest single ZIP member the worker will unpack (200 MB). Same cap as
# the backend inspector: a zip bomb (GBs of vertices behind a small file)
# must not exhaust memory. ZipInfo.file_size is the *decompressed* size,
# checked before any read.
MAX_ZIP_MEMBER_BYTES = 200 * 1024 * 1024

# Keep the 3MF core namespace unprefixed when re-serializing model XML
# (matches how slicers write it); other namespaces get nsN: prefixes,
# which is still valid XML with the same URIs.
ET.register_namespace("", "http://schemas.microsoft.com/3dmanufacturing/core/2015/02")


def _read_zip_member(zin: zipfile.ZipFile, name: str,
                     max_bytes: int = MAX_ZIP_MEMBER_BYTES) -> bytes:
    """Read one ZIP member, enforcing max_bytes on both declared and actual
    decompressed bytes so a spoofed ZIP header cannot bypass the cap."""
    info = zin.getinfo(name)
    if info.file_size > max_bytes:
        raise ValueError(
            f"3MF member {name!r} is {info.file_size / (1024 * 1024):.0f} MB "
            f"(limit {max_bytes // (1024 * 1024)} MB) -- refusing to unpack it.")
    chunks: list[bytes] = []
    total = 0
    with zin.open(info, "r") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"3MF member {name!r} exceeds the "
                    f"{max_bytes // (1024 * 1024)} MB decompressed limit -- refusing to unpack it.")
            chunks.append(chunk)
    return b"".join(chunks)


def _local(tag) -> str:
    """Element tag without its namespace: '{ns}vertex' -> 'vertex'."""
    return tag.split("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_model_xml(data: bytes) -> ET.Element:
    """Parse a 3D/*.model document. Elements are matched by local name and
    attributes by name, so vertex parsing no longer depends on attribute
    order. DTDs are rejected outright (billion-laughs guard on untrusted
    model files)."""
    if b"<!doctype" in data.lower():
        raise ValueError("3MF model XML contains a DOCTYPE")
    return ET.fromstring(data)


_ITEM_RE = re.compile(r'<item\b([^>]*?)/>')
_OBJECTID_RE = re.compile(r'objectid="(\d+)"')
_TRANSFORM_RE = re.compile(r'transform="([^"]+)"')


def scale_3mf(src: Path, dest: Path, sx: float, sy: float, sz: float) -> None:
    """Copy a 3MF scaling all model vertices by (sx, sy, sz).

    Vertices are scaled through ElementTree (attributes read by name), so
    the parse no longer depends on attribute order or on vertices having
    exactly three attributes -- a reordered or extended <vertex> used to
    be silently skipped by the old regex.
    """
    with zipfile.ZipFile(src) as zin, \
            zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zout:
        for n in zin.namelist():
            data = _read_zip_member(zin, n)
            if n.startswith("3D/") and n.endswith(".model"):
                root = _parse_model_xml(data)
                for el in root.iter():
                    if _local(el.tag) != "vertex":
                        continue
                    try:
                        el.set("x", f"{float(el.get('x')) * sx:.3f}")
                        el.set("y", f"{float(el.get('y')) * sy:.3f}")
                        el.set("z", f"{float(el.get('z')) * sz:.3f}")
                    except (TypeError, ValueError):
                        continue
                data = ET.tostring(root, encoding="UTF-8", xml_declaration=True)
            zout.writestr(n, data)


def _parse_object_bboxes(model_xml: bytes) -> dict[int, tuple]:
    """object id -> (minx, miny, minz, maxx, maxy, maxz) in object space."""
    out: dict[int, tuple] = {}
    root = _parse_model_xml(model_xml)
    for obj in root.iter():
        if _local(obj.tag) != "object":
            continue
        try:
            oid = int(obj.get("id"))
        except (TypeError, ValueError):
            continue
        mins = [float("inf")] * 3
        maxs = [float("-inf")] * 3
        n = 0
        for el in obj.iter():
            if _local(el.tag) != "vertex":
                continue
            try:
                v = (float(el.get("x")), float(el.get("y")), float(el.get("z")))
            except (TypeError, ValueError):
                continue
            n += 1
            for i in range(3):
                mins[i] = min(mins[i], v[i])
                maxs[i] = max(maxs[i], v[i])
        if n:
            out[oid] = (mins[0], mins[1], mins[2], maxs[0], maxs[1], maxs[2])
    return out


def _parse_transform(s: str | None) -> list[float]:
    if not s:
        return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0]
    vals = [float(x) for x in s.split()]
    if len(vals) != 12:
        raise ValueError(f"bad 3MF transform ({len(vals)} values)")
    return vals


def _transform_bbox(bbox: tuple, t: list[float]) -> tuple:
    """Transform an object-space bbox by a 3MF 3x4 row-major matrix."""
    (x0, y0, z0, x1, y1, z1) = bbox
    pts = []
    for x in (x0, x1):
        for y in (y0, y1):
            for z in (z0, z1):
                pts.append((
                    t[0] * x + t[1] * y + t[2] * z + t[3],
                    t[4] * x + t[5] * y + t[6] * z + t[7],
                    t[8] * x + t[9] * y + t[10] * z + t[11],
                ))
    xs, ys, zs = zip(*pts)
    return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))


def arrange_copies(src: Path, dest: Path, copies: int) -> dict:
    """Lay out `copies` duplicates of the 3MF build on a centered grid.

    Returns {"cols", "rows", "footprint": [w, d]}. Raises ValueError when the
    copies cannot fit the bed.
    """
    with zipfile.ZipFile(src) as zin:
        names = zin.namelist()
        # Cap the total unpacked size of the non-model members as well as
        # each member: reading them all into a dict is the zip-bomb vector.
        others: dict[str, bytes] = {}
        others_total = 0
        for n in names:
            if n == "3D/3dmodel.model":
                continue
            data = _read_zip_member(zin, n)
            others_total += len(data)
            if others_total > MAX_ZIP_MEMBER_BYTES:
                raise ValueError(
                    f"3MF non-model members total over {MAX_ZIP_MEMBER_BYTES // (1024 * 1024)} MB "
                    "-- refusing to unpack them.")
            others[n] = data
        model_xml = _read_zip_member(zin, "3D/3dmodel.model")

    bboxes: dict[int, tuple] = {}
    with zipfile.ZipFile(src) as zin:
        for n in names:
            if n.startswith("3D/") and n.endswith(".model"):
                bboxes.update(_parse_object_bboxes(_read_zip_member(zin, n)))

    build_m = re.search(r"<build>(.*?)</build>", model_xml.decode("utf-8", "replace"), re.S)
    if not build_m:
        raise ValueError("3MF has no <build> section; cannot duplicate items.")
    items = []
    for im in _ITEM_RE.finditer(build_m.group(1)):
        attrs = im.group(1)
        oid_m = _OBJECTID_RE.search(attrs)
        if not oid_m:
            continue
        t_m = _TRANSFORM_RE.search(attrs)
        items.append((im.group(0), int(oid_m.group(1)),
                      _parse_transform(t_m.group(1) if t_m else None)))
    if not items:
        raise ValueError("3MF build has no printable items.")
    missing = [oid for _, oid, _ in items if oid not in bboxes]
    if missing:
        raise ValueError(f"3MF references missing object(s) {missing}; cannot lay out copies.")

    # Union bbox of the whole build in build space.
    ux0, uy0, uz0 = float("inf"), float("inf"), float("inf")
    ux1, uy1, uz1 = float("-inf"), float("-inf"), float("-inf")
    for _, oid, t in items:
        x0, y0, z0, x1, y1, z1 = _transform_bbox(bboxes[oid], t)
        ux0, uy0, uz0 = min(ux0, x0), min(uy0, y0), min(uz0, z0)
        ux1, uy1, uz1 = max(ux1, x1), max(uy1, y1), max(uz1, z1)
    w, d, h = ux1 - ux0, uy1 - uy0, uz1 - uz0
    if h > _BED_Z:
        raise ValueError(f"Model is {h:.0f}mm tall after scaling; the U1 fits {_BED_Z:.0f}mm.")

    info = {"cols": 1, "rows": 1, "footprint": [round(w, 1), round(d, 1)]}
    new_items_xml = ""
    if copies > 1:
        if w > _BED_X or d > _BED_Y:
            raise ValueError(
                f"Model footprint is {w:.0f}x{d:.0f}mm; it doesn't fit the "
                f"{_BED_X:.0f}x{_BED_Y:.0f}mm bed.")
        max_cols = max(1, int((_BED_X + _COPY_GAP) // (w + _COPY_GAP)))
        max_rows = max(1, int((_BED_Y + _COPY_GAP) // (d + _COPY_GAP)))
        # Most-square grid that fits: minimize the long side, then imbalance.
        best = None
        for cc in range(1, min(copies, max_cols) + 1):
            rr = (copies + cc - 1) // cc
            if rr > max_rows:
                continue
            key = (max(cc, rr), abs(cc - rr), -cc)
            if best is None or key < best[0]:
                best = (key, cc, rr)
        if best is None:
            raise ValueError(
                f"Only {max_cols * max_rows} copie(s) of this size fit on the bed; "
                f"asked for {copies}.")
        _, cols, rows = best
        info.update(cols=cols, rows=rows)
        # Center the grid on the original build position: every copy (the
        # first included) is re-emitted at its grid cell, translated from the
        # original union center.
        ucx, ucy = (ux0 + ux1) / 2, (uy0 + uy1) / 2
        grid_w = cols * w + (cols - 1) * _COPY_GAP
        grid_d = rows * d + (rows - 1) * _COPY_GAP
        for k in range(copies):
            c, r = k % cols, k // cols
            cell_cx = ucx + c * (w + _COPY_GAP) + w / 2 - grid_w / 2
            cell_cy = ucy + r * (d + _COPY_GAP) + d / 2 - grid_d / 2
            tx, ty = cell_cx - ucx, cell_cy - ucy
            for xml, oid, t in items:
                nt = list(t)
                nt[3] += tx  # pre-multiplying by a translation shifts t
                nt[7] += ty
                t_str = " ".join(f"{v:.3f}" for v in nt)
                if _TRANSFORM_RE.search(xml):
                    new_xml = _TRANSFORM_RE.sub(f'transform="{t_str}"', xml)
                else:  # item had no transform attribute (identity)
                    new_xml = xml[:-2].rstrip() + f' transform="{t_str}"/>'
                new_items_xml += new_xml

    # splice new items into the build section (for copies > 1 the grid
    # replaces the original items; for a single copy the build is untouched)
    def _splice(m: re.Match) -> str:
        inner = new_items_xml if copies > 1 else m.group(1)
        return "<build>" + inner + "</build>"

    new_model = re.sub(r"<build>(.*?)</build>",
                       _splice, model_xml.decode("utf-8", "replace"),
                       count=1, flags=re.S).encode()
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zout:
        for n, data in others.items():
            zout.writestr(n, data)
        zout.writestr("3D/3dmodel.model", new_model)
    return info


# ------------------------------------------------- adaptive layer heights
#
# Per-job override (v1.0.23): thin layers where the model's surface is
# nearly flat (domes, shallow slopes), full preset height on steep walls.
# OrcaSlicer's CLI ignores the adaptive_layer_height config key, but its
# 3MF reader honors a per-object height profile in
# Metadata/layer_heights_profile.txt -- the file the GUI's "Variable layer
# height" tool saves. The computation below ports that tool's Adaptive
# button (libslic3r SlicingAdaptive.cpp / Slicing.cpp), following the
# MIT-licensed port in u1-maker-hub (github.com/acherifi/u1-maker-hub,
# src/lib/layerHeights.ts and src/lib/geometry.ts). One deliberate
# deviation: triangle transforms use this module's column-vector
# convention (_parse_transform/_transform_bbox, translation at indices
# 3/7/11 -- production-proven by the copies feature), not the reference's
# row-vector reading of the same attribute string.
#
# The profile must be computed from the FINAL geometry (after sanitize,
# scale and copies), so it runs here in the worker, on the exact file
# handed to run_slice. Like scale/copies it is 3MF-only: STL/OBJ inputs
# never become a 3MF in this pipeline, so there is nothing to inject a
# profile into for them.

LAYER_HEIGHTS_PROFILE = "Metadata/layer_heights_profile.txt"
_ADAPTIVE_MAX_STEP = 0.04  # most a layer may differ from the one below (mm)
_ADAPTIVE_EPSILON = 1e-4


def _height_for_slope(sin: float, cos: float, base: float) -> float:
    """Thickest layer that keeps a face's stair steps within the allowed
    error: the error triangle of a step has a constant area. `sin` and
    `cos` are those of the angle between the face and the bed."""
    if cos > 1e-5:
        return min(base / 0.184, 1.44 * base * math.sqrt(sin / cos))
    return base / 0.184


def _adaptive_profile(faces: list, top: float, limits: dict) -> list:
    """The height profile as OrcaSlicer stores it: z, height, z, height...
    from the bed to `top`, one point per layer. `faces` is a list of
    (lowest z, highest z, thickest allowed layer) triples sorted by lowest
    then highest z. Each layer is as thick as the faces it crosses allow,
    within the limits."""
    count = len(faces)
    first = limits["first"]
    min_h, max_h = limits["min"], limits["max"]
    profile = [0.0, first, first, first]
    z = first
    previous = None
    # First face that still reaches above z; faces before it are below
    # the current layer.
    current = 0
    while z + _ADAPTIVE_EPSILON < top:
        height = max_h
        i = current
        hit = False
        # Faces the bottom of this layer cuts through.
        while i < count:
            lo, hi, limit = faces[i]
            if lo >= z:
                break
            if hi <= z:
                i += 1
                continue
            if not hit:
                hit = True
                current = i
            # A face that only touches the layer would ask for a
            # needlessly thin one.
            if hi >= z + _ADAPTIVE_EPSILON:
                height = min(height, limit)
            i += 1
        height = max(height, min_h)
        # Faces that start inside the layer: follow their slope, or stop
        # the layer right under them.
        if height > min_h:
            while i < count:
                lo, hi, limit = faces[i]
                gap = lo - z
                if gap >= height:
                    break
                if hi >= z + _ADAPTIVE_EPSILON:
                    if limit < gap:
                        height = gap
                    elif limit < height:
                        height = limit
                i += 1
            height = max(height, min_h)
        # No sudden change between neighbours; the layer above the first
        # one is free, as with equal layers.
        if previous is not None:
            height = max(previous - _ADAPTIVE_MAX_STEP,
                         min(previous + _ADAPTIVE_MAX_STEP, height))
        profile.append(z)
        profile.append(height)
        previous = height
        z += height
    gap = top - profile[-2]
    if gap > 0:
        profile.append(top)
        profile.append(max(min_h, min(max_h, gap)))
    return profile


def _height_at(profile: list, z: float) -> float:
    """The profile's height at z: straight lines between its points."""
    i = 0
    n = len(profile)
    while i + 2 < n and z >= profile[i + 2]:
        i += 2
    if i + 2 >= n:
        return profile[i + 1]
    z1, h1 = profile[i], profile[i + 1]
    z2, h2 = profile[i + 2], profile[i + 3]
    return h1 + (h2 - h1) * ((z - z1) / (z2 - z1))


def _planned_layers(profile: list, top: float, limits: dict) -> list:
    """The top of each layer OrcaSlicer makes from a profile
    (generate_object_layers in Slicing.cpp)."""
    first, min_h = limits["first"], limits["min"]
    out = [first]
    z = first
    while True:
        if z + 0.5 * min_h >= top:
            break
        height = _height_at(profile, z + 0.5 * min_h)
        if z + 0.5 * height >= top:
            break
        z += height
        out.append(z)
    return out


def _profile_up_to(profile: list, breaks: list, top: float) -> list:
    """The shared profile cut for an object that ends at `top`. Objects on
    one plate must agree point by point where they overlap, or OrcaSlicer
    refuses the prime tower; `breaks` are the tops of all the shorter
    objects, so each of them ends on a point every taller one also has."""
    out: list = []
    cuts = sorted(b for b in breaks if b <= top)
    c = 0
    i = 0
    n = len(profile)
    while i < n:
        while c < len(cuts) and cuts[c] < profile[i]:
            out.append(cuts[c])
            out.append(_height_at(profile, cuts[c]))
            c += 1
        if profile[i] > top:
            break
        out.append(profile[i])
        out.append(profile[i + 1])
        i += 2
    while c < len(cuts):
        out.append(cuts[c])
        out.append(_height_at(profile, cuts[c]))
        c += 1
    return out


def _apply_transform(t: list, x: float, y: float, z: float) -> tuple:
    """Apply a 3MF transform to a point, in this module's column-vector
    convention (same formula as _transform_bbox)."""
    return (
        t[0] * x + t[1] * y + t[2] * z + t[3],
        t[4] * x + t[5] * y + t[6] * z + t[7],
        t[8] * x + t[9] * y + t[10] * z + t[11],
    )


def _compose_transform(a: list, b: list) -> list:
    """The transform that applies `a` first, then `b`, in the same
    convention as _apply_transform."""
    out = [0.0] * 12
    for r in range(3):
        for c in range(3):
            out[r * 4 + c] = sum(b[r * 4 + k] * a[k * 4 + c] for k in range(3))
        out[r * 4 + 3] = (sum(b[r * 4 + k] * a[k * 4 + 3] for k in range(3))
                          + b[r * 4 + 3])
    return out


def _attr_local(el, name: str):
    """Attribute value by local name: 3MF production attributes are
    namespaced (p:path arrives as '{.../production/2015/06}path')."""
    v = el.get(name)
    if v is not None:
        return v
    suffix = "}" + name
    for k, val in el.attrib.items():
        if k.endswith(suffix):
            return val
    return None


def _parse_model_objects(root) -> dict:
    """object id -> {"mesh": (vertices, triangles) | None, "components":
    [(path, objectid, transform)]} for one .model document. Component
    paths are normalized (leading '/' stripped) to match ZIP member
    names."""
    objects: dict = {}
    for obj in root.iter():
        if _local(obj.tag) != "object":
            continue
        oid = obj.get("id")
        if oid is None:
            continue
        mesh = None
        components: list = []
        for child in obj:
            kind = _local(child.tag)
            if kind == "mesh":
                verts: list = []
                tris: list = []
                for el in child.iter():
                    lk = _local(el.tag)
                    if lk == "vertex":
                        try:
                            verts.append((float(el.get("x")), float(el.get("y")),
                                          float(el.get("z"))))
                        except (TypeError, ValueError):
                            verts.append((0.0, 0.0, 0.0))
                    elif lk == "triangle":
                        try:
                            tris.append((int(el.get("v1")), int(el.get("v2")),
                                         int(el.get("v3"))))
                        except (TypeError, ValueError):
                            continue
                mesh = (verts, tris)
            elif kind == "components":
                for comp in child:
                    if _local(comp.tag) != "component":
                        continue
                    path = _attr_local(comp, "path")
                    components.append((
                        path.lstrip("/") if path else None,
                        comp.get("objectid") or "",
                        _parse_transform(comp.get("transform")),
                    ))
        objects[oid] = {"mesh": mesh, "components": components}
    return objects


_SETTINGS_OBJECT_RE = re.compile(r'<object id="(\d+)">([\s\S]*?)</object>')
_SETTINGS_PART_RE = re.compile(r'<part id="(\d+)"([^>]*)>([\s\S]*?)</part>')
_SETTINGS_PLATE_RE = re.compile(r"<plate>[\s\S]*?</plate>")
_SETTINGS_INSTANCE_RE = re.compile(r"<model_instance>([\s\S]*?)</model_instance>")
_SUBTYPE_RE = re.compile(r'subtype="([^"]*)"')


def _parse_settings_objects(config: str) -> dict:
    """object id -> {"parts": {part id: {"solid": bool}}} from
    model_settings.config. Only part solidity matters for layer heights
    (negative parts, modifiers and support blockers/enforcers do not
    print); extruder assignment does not affect the profile."""
    objects: dict = {}
    for m in _SETTINGS_OBJECT_RE.finditer(config):
        parts: dict = {}
        for p in _SETTINGS_PART_RE.finditer(m.group(2)):
            sm = _SUBTYPE_RE.search(p.group(2))
            subtype = sm.group(1) if sm else "normal_part"
            parts[p.group(1)] = {"solid": subtype == "normal_part"}
        objects[m.group(1)] = {"parts": parts}
    return objects


def _parse_settings_plates(config: str, items: list) -> dict:
    """plater_id -> [build item indices] from model_settings.config. The
    nth build item of an object is its nth instance."""
    plates: dict = {}
    for block_m in _SETTINGS_PLATE_RE.finditer(config):
        block = block_m.group(0)
        pid_m = re.search(r'key="plater_id" value="(\d+)"', block)
        index = int(pid_m.group(1)) if pid_m else len(plates) + 1
        picked: list = []
        for inst in _SETTINGS_INSTANCE_RE.finditer(block):
            body = inst.group(1)
            oid_m = re.search(r'key="object_id" value="(\d+)"', body)
            if not oid_m:
                continue
            iid_m = re.search(r'key="instance_id" value="(\d+)"', body)
            instance = int(iid_m.group(1)) if iid_m else 0
            matches = [i for i, it in enumerate(items)
                       if it["objectid"] == oid_m.group(1)]
            if instance < len(matches):
                picked.append(matches[instance])
        plates[index] = picked
    return plates


def _walk_item(objects: dict, item: dict, parts: dict):
    """Yield (mesh, world_transform) for a build item: its own mesh plus
    each solid component part's mesh, transforms composed component-then-
    item. Bambu numbers parts like the sub-objects they come from."""
    top = objects.get(f"#{item['objectid']}")
    if top is None:
        return
    if top["mesh"] is not None:
        yield top["mesh"], item["transform"]
    for path, sub_id, comp_t in top["components"]:
        part = parts.get(sub_id)
        if part is not None and not part["solid"]:
            continue
        sub = objects.get(f"{path or ''}#{sub_id}")
        if sub is None or sub["mesh"] is None:
            continue
        yield sub["mesh"], _compose_transform(comp_t, item["transform"])


def _collect_plate_geometry(zin: zipfile.ZipFile, plater_id: int, limits: dict):
    """Faces, object tops and object order for one plate of a 3MF.

    Returns (faces, tops, order): faces is the unsorted list of (lowest z,
    highest z, thickest allowed layer) triples for slope-limiting faces on
    the plate; tops maps object id -> world-space top z, measured on the
    object's first build item (as OrcaSlicer measures it); order lists
    object ids in first-build-item order (OrcaSlicer's object numbering).
    Returns None when the archive has no build items.
    """
    names = set(zin.namelist())
    config = ""
    if "Metadata/model_settings.config" in names:
        config = _read_zip_member(
            zin, "Metadata/model_settings.config").decode("utf-8", "replace")
    root = _parse_model_xml(_read_zip_member(zin, "3D/3dmodel.model"))
    objects: dict = {}
    for oid, d in _parse_model_objects(root).items():
        objects[f"#{oid}"] = d
    # Component files the root document points to (one level of nesting,
    # as in Bambu/Orca projects).
    paths = set()
    for d in list(objects.values()):
        for path, _oid, _t in d["components"]:
            if path:
                paths.add(path)
    for p in sorted(paths):
        if p not in names:
            continue
        sub_root = _parse_model_xml(_read_zip_member(zin, p))
        for oid, d in _parse_model_objects(sub_root).items():
            objects[f"{p}#{oid}"] = d

    items: list = []
    for el in root.iter():
        if _local(el.tag) != "build":
            continue
        for item_el in el:
            if _local(item_el.tag) != "item":
                continue
            items.append({
                "objectid": item_el.get("objectid") or "",
                "transform": _parse_transform(item_el.get("transform")),
            })
        break
    if not items:
        return None

    settings_objects = _parse_settings_objects(config)
    plates = _parse_settings_plates(config, items)
    listed = plates.get(plater_id) if plater_id > 0 else None
    picked = listed if listed else list(range(len(items)))
    picked_set = set(picked)
    first_item: dict = {}
    for i, it in enumerate(items):
        first_item.setdefault(it["objectid"], i)
    on_plate = {items[i]["objectid"] for i in picked}
    indices = picked_set | {first_item[oid] for oid in on_plate}

    tops: dict = {}
    raw: list = []
    base, max_h = limits["base"], limits["max"]
    for i in indices:
        item = items[i]
        oid = item["objectid"]
        measures = first_item.get(oid) == i
        shapes = i in picked_set
        parts = settings_objects.get(oid, {}).get("parts", {})
        for mesh, world_t in _walk_item(objects, item, parts):
            verts, tris = mesh
            for a, b, c in tris:
                if a >= len(verts) or b >= len(verts) or c >= len(verts):
                    continue
                pts = [_apply_transform(world_t, *verts[a]),
                       _apply_transform(world_t, *verts[b]),
                       _apply_transform(world_t, *verts[c])]
                zs = (pts[0][2], pts[1][2], pts[2][2])
                lo, hi = min(zs), max(zs)
                if measures and hi > tops.get(oid, float("-inf")):
                    tops[oid] = hi
                if not shapes:
                    continue
                ux, uy, uz = (pts[1][0] - pts[0][0], pts[1][1] - pts[0][1],
                              pts[1][2] - pts[0][2])
                vx, vy, vz = (pts[2][0] - pts[0][0], pts[2][1] - pts[0][1],
                              pts[2][2] - pts[0][2])
                nx, ny, nz = (uy * vz - uz * vy, uz * vx - ux * vz,
                              ux * vy - uy * vx)
                length = math.sqrt(nx * nx + ny * ny + nz * nz)
                if length == 0:
                    continue
                limit = _height_for_slope(math.hypot(nx, ny) / length,
                                          abs(nz) / length, base)
                # A face that allows the thickest layer never changes
                # the result.
                if limit < max_h:
                    raw.append((lo, hi, limit))
    order = list(first_item.keys())
    return raw, tops, order


def write_adaptive_3mf(src: Path, dest: Path, plate: int, limits: dict) -> dict | None:
    """Copy `src` to `dest` with an adaptive layer-height profile embedded
    for the objects on `plate` (0-based, as in the jobs DB). Returns the
    plan {"min", "max", "layers", "fixed_count"}, or None when there is
    nothing to adapt."""
    with zipfile.ZipFile(src) as zin:
        if "3D/3dmodel.model" not in zin.namelist():
            return None
        collected = _collect_plate_geometry(zin, plate + 1, limits)
        if collected is None:
            return None
        faces, tops, order = collected
        if not tops:
            return None
        top = max(tops.values())
        if not math.isfinite(top) or top <= limits["first"] + _ADAPTIVE_EPSILON:
            return None
        faces.sort(key=lambda f: (f[0], f[1]))
        profile = _adaptive_profile(faces, top, limits)
        breaks = sorted({t for t in tops.values() if t < top})
        lines = []
        for oid in order:
            if oid not in tops:
                continue
            pts = _profile_up_to(profile, breaks, tops[oid])
            body = ";".join(f"{v:.6f}" for v in pts)
            lines.append(f"object_id={order.index(oid) + 1}|{body}")
        if not lines:
            return None
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zout:
            for n in zin.namelist():
                if n == LAYER_HEIGHTS_PROFILE:
                    continue
                zout.writestr(n, _read_zip_member(zin, n))
            zout.writestr(LAYER_HEIGHTS_PROFILE, "\n".join(lines) + "\n")
    layers = _planned_layers(profile, top, limits)
    heights = [layers[i + 1] - layers[i] for i in range(len(layers) - 1)]
    return {
        "min": min(heights) if heights else limits["base"],
        "max": max(heights) if heights else limits["base"],
        "layers": layers,
        "fixed_count": 1 + max(0, math.ceil(
            (top - limits["first"]) / limits["base"] - 0.5)),
    }


def _profile_float(value) -> float | None:
    """First numeric value of a profile setting (settings may be stored
    per-extruder as a list, or as a plain string/number)."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _adaptive_limits(process_profile_path: str) -> dict | None:
    """Layer limits for the adaptive profile, read from the job's final
    process profile (so the first-layer-height override is honored) plus
    the machine profile's nozzle minimum. None when the profile carries
    no usable layer heights."""
    try:
        proc = json.loads(Path(process_profile_path).read_text())
    except Exception:
        return None
    base = _profile_float(proc.get("layer_height"))
    first = _profile_float(proc.get("initial_layer_print_height"))
    if first is None:
        first = base
    if not base or not first or base <= 0 or first <= 0:
        return None
    nozzle_min = None
    try:
        machine = json.loads(Path(MACHINE_PROFILE).read_text())
        nozzle_min = _profile_float(machine.get("min_layer_height"))
    except Exception:
        pass
    if not nozzle_min or nozzle_min <= 0:
        nozzle_min = 0.08
    return {"first": first, "base": base,
            "min": min(nozzle_min, base), "max": base}


def _profile_with_tree_hybrid(job_dir: Path, proc_profile: str) -> str:
    """Return the process profile path to slice with, patching
    support_style to tree_hybrid in a job-dir copy when tree supports are
    on: OrcaSlicer refuses variable layer heights with its default
    organic tree supports. The shared profile is never mutated; returns
    the original path when no patch is needed."""
    try:
        data = json.loads(Path(proc_profile).read_text())
    except Exception as exc:
        raise RuntimeError(
            f"could not read process profile {proc_profile}: {exc}") from exc
    if str(data.get("enable_support", "0")) != "1":
        return proc_profile
    if "tree" not in str(data.get("support_type", "")).lower():
        return proc_profile
    if str(data.get("support_style", "")) == "tree_hybrid":
        return proc_profile
    data["support_style"] = "tree_hybrid"
    out = job_dir / "process_adaptive.json"
    out.write_text(json.dumps(data, indent=2))
    return str(out)


_Z_MARKER_RE = re.compile(r"^;Z:([\d.]+)", re.M)


def layers_applied(gcode_path: Path, plan: dict) -> bool:
    """Whether the sliced G-code has the planned layers. OrcaSlicer drops
    a profile without a word when it does not end at the object's top,
    and then slices equal layers. When the G-code carries no ;Z: markers
    at all there is nothing to check against and the plan is assumed
    applied (the check is best-effort, not a gate)."""
    text = Path(gcode_path).read_text(encoding="utf-8", errors="replace")
    sliced = sorted(float(m.group(1)) for m in _Z_MARKER_RE.finditer(text))
    if not sliced:
        return True
    layers = plan["layers"]
    found = 0
    s = 0
    for z in layers:
        while s < len(sliced) and sliced[s] < z - 0.002:
            s += 1
        if s < len(sliced) and abs(sliced[s] - z) <= 0.002:
            found += 1
    return found >= 0.9 * len(layers)


# ------------------------------------------------------------------ slicing

def run_slice(job_dir, input_path, plate, filament_paths, process_profile=None):
    """Run Orca headless. Returns (ok, combined_output, gcode_path|None, returncode)."""
    outdir = job_dir / "sliced"
    outdir.mkdir(exist_ok=True)
    proc_profile = process_profile or PROCESS_PROFILE
    cmd = [
        "xvfb-run", "-a", ORCA_BIN,
        "--datadir", ORCA_DATADIR,  # 2.5.0: CLI loads system presets from <datadir>/system/
        "--allow-newer-file",  # tolerate 3MFs saved by newer slicers
        "--slice", str(plate + 1),  # job plate is 0-based; CLI is 1-based
        "--load-settings", f"{MACHINE_PROFILE};{proc_profile}",
        "--load-filaments", ";".join(filament_paths),
        "--outputdir", str(outdir),
        str(input_path),
    ]
    log.info("slicing: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        return False, combined, None, proc.returncode
    gcodes = sorted(outdir.glob("plate_*.gcode"), key=lambda p: p.stat().st_mtime)
    gcode = gcodes[-1] if gcodes else None
    if gcode is None:
        return False, combined + "\n[bridge] CLI exited 0 but no plate_*.gcode was produced", None, proc.returncode
    return True, combined, gcode, proc.returncode


def process_job(conn: sqlite3.Connection, job_id: str) -> None:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["status"] != "slicing":
        _set(conn, job_id, claimed_by=None)
        return
    job_dir = DATA_DIR / "jobs" / job_id
    plan = json.loads(row["plan_json"] or "[]")
    slot_spools = json.loads(row["slot_spools_json"] or "{}")
    input_path = Path(row["input_path"])
    plate = row["plate"] or 0

    _append_log(conn, job_id, "info",
                f"Slicing plate {plate + 1} of {row['plates']} on the U1 profiles...")
    quality = (row["quality"] or "standard")
    _append_log(conn, job_id, "info", f"Quality preset: {quality}.")
    # Per-job slicer overrides (v1.0.18): validated by the API at confirm
    # time and stored as JSON. first_layer_temp is filament-side, so it is
    # split out here and patched into the filament profiles below.
    overrides: dict = {}
    try:
        overrides = json.loads(row["overrides_json"] or "{}") or {}
        if not isinstance(overrides, dict):
            overrides = {}
    except (ValueError, TypeError, IndexError, KeyError):
        overrides = {}
    first_layer_temp = overrides.pop("first_layer_temp", None)
    # Adaptive layer height (v1.0.23) is likewise not a process-profile
    # key: it is handled below by embedding a layer-height profile in the
    # 3MF, so it is split out here too.
    adaptive_layers = bool(overrides.pop("adaptive_layer_height", False))
    first_layer_check = False
    try:
        first_layer_check = bool(row["first_layer_check"])
    except (IndexError, KeyError):
        pass
    if overrides:
        _append_log(conn, job_id, "info",
                    "Slicer overrides: " + ", ".join(
                        f"{k}={v}" for k, v in sorted(overrides.items(),
                                                       key=lambda kv: kv[0])) + ".")
    if first_layer_temp is not None:
        _append_log(conn, job_id, "info",
                    f"First-layer temperature override: {first_layer_temp}°C.")
    try:
        filament_paths = build_filament_profiles(
            job_dir, plan, slot_spools, first_layer_temp=first_layer_temp)
    except Exception as exc:
        _fail(conn, job_id, f"Could not build filament profiles: {exc}", "slice_failed")
        return

    # Sanitize 3MFs up front: foreign (Bambu/MakerWorld) 3MFs carry an
    # Application version stamp and printer-specific project config that
    # crash or block the headless CLI. Sanitizing keeps geometry + paint.
    # Grab the 3MF's own thumbnail first -- the CLI never embeds previews,
    # so we splice it into the G-code ourselves after slicing.
    thumb_bytes = None
    if input_path.suffix.lower() == ".3mf":
        thumb_bytes = extract_3mf_thumbnail(input_path)
        if thumb_bytes is None:
            _append_log(conn, job_id, "info",
                        "No thumbnail found in 3MF; print preview will be unavailable.")
    if input_path.suffix.lower() == ".3mf":
        try:
            clean = job_dir / "model_sanitized.3mf"
            sanitize_3mf(input_path, clean)
            input_path = clean
            _append_log(conn, job_id, "info",
                        "Sanitized 3MF (stripped foreign metadata/project config).")
        except Exception as exc:
            # Fail closed: sanitizing is the security boundary for untrusted
            # downloads. Falling back to the original file would feed a
            # sanitizer-evading 3MF straight to the slicer, so a sanitize
            # error fails the job instead.
            _fail(conn, job_id, f"3MF sanitization failed: {exc}", "slice_failed")
            return

    # Scale then duplicate (copies are laid out from the scaled footprint).
    try:
        scale = {"x": 1.0, "y": 1.0, "z": 1.0}
        try:
            scale.update({k: float(v) for k, v in
                          json.loads(row["scale_json"] or "{}").items()
                          if k in scale})
        except (TypeError, ValueError, AttributeError):
            pass
        copies = row["copies"] or 1
    except Exception:
        scale, copies = {"x": 1.0, "y": 1.0, "z": 1.0}, 1
    if input_path.suffix.lower() == ".3mf":
        try:
            if any(abs(scale[a] - 1.0) > 1e-9 for a in ("x", "y", "z")):
                scaled = job_dir / "model_scaled.3mf"
                scale_3mf(input_path, scaled, scale["x"], scale["y"], scale["z"])
                input_path = scaled
                _append_log(conn, job_id, "info",
                            f"Scaled model to {scale['x']:.0%} x {scale['y']:.0%} x {scale['z']:.0%}.")
            if copies > 1:
                duped = job_dir / "model_copies.3mf"
                info = arrange_copies(input_path, duped, int(copies))
                input_path = duped
                _append_log(conn, job_id, "info",
                            f"Arranged {copies} copies "
                            f"({info['cols']}x{info['rows']} grid).")
        except Exception as exc:
            _fail(conn, job_id, f"Could not prepare model for slicing: {exc}",
                  "slice_failed")
            return

    supports_mode = None
    try:
        supports_mode = row["supports_mode"]
    except (IndexError, KeyError):
        pass
    if (supports_mode or "model") != "model":
        _append_log(conn, job_id, "info",
                    f"Supports override: {supports_mode} (model file default ignored).")
    try:
        proc_profile = process_profile_with_overrides(
            job_dir, row["quality"], supports_mode, overrides)
    except Exception as exc:
        _fail(conn, job_id, f"Could not apply slicer overrides: {exc}", "slice_failed")
        return

    # Adaptive layer height (v1.0.23): compute the profile from the final
    # geometry (post sanitize/scale/copies) and embed it in a copy of the
    # 3MF. Any failure falls back to a normal fixed-height slice -- the
    # toggle is an enhancement, never a reason to fail the print -- but
    # the fallback is always logged. STL/OBJ inputs have no 3MF to carry
    # the profile, so the toggle is a logged no-op for them.
    layer_plan = None
    if adaptive_layers:
        if input_path.suffix.lower() != ".3mf":
            _append_log(conn, job_id, "info",
                        "Adaptive layer height needs a 3MF model; slicing "
                        "this job with fixed layer heights.")
        else:
            try:
                limits = _adaptive_limits(proc_profile)
                if limits is None:
                    _append_log(conn, job_id, "warning",
                                "Adaptive layer height: could not read layer "
                                "heights from the process profile; slicing "
                                "with fixed layer heights.")
                else:
                    adapted = job_dir / "model_adaptive.3mf"
                    layer_plan = write_adaptive_3mf(
                        input_path, adapted, plate, limits)
                    if layer_plan is None:
                        _append_log(conn, job_id, "info",
                                    "Adaptive layer height: nothing to adapt "
                                    "in this model; slicing with fixed layer "
                                    "heights.")
                    else:
                        proc_profile = _profile_with_tree_hybrid(
                            job_dir, proc_profile)
                        input_path = adapted
                        _append_log(conn, job_id, "info",
                                    "Adaptive layer heights: "
                                    f"{layer_plan['min']:.2f}–{layer_plan['max']:.2f} mm, "
                                    f"{len(layer_plan['layers'])} layers instead of "
                                    f"{layer_plan['fixed_count']}.")
            except Exception as exc:
                layer_plan = None
                _append_log(conn, job_id, "warning",
                            f"Adaptive layer height failed ({exc}); slicing "
                            "with fixed layer heights.")

    ok, output, gcode, returncode = run_slice(
        job_dir, input_path, plate, filament_paths,
        process_profile=proc_profile)

    # (3MFs are sanitized up front; no retry path remains.)

    # Job may have been cancelled while slicing -- don't clobber that.
    # NOTE: use a separate variable; `row` still holds the full job record
    # (including slot_toolheads_json) fetched at the start of process_job.
    status_row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
    if status_row is None or status_row["status"] != "slicing":
        _set(conn, job_id, claimed_by=None)
        return

    if ok and gcode is not None and layer_plan is not None:
        try:
            if not layers_applied(gcode, layer_plan):
                _append_log(conn, job_id, "warning",
                            "Adaptive layer height: the slicer did not apply "
                            "the layer-height profile; this print uses fixed "
                            "layer heights.")
        except Exception:
            pass  # best-effort verification; never fail a good slice over it

    if ok and gcode is not None:
        try:
            toolmap = json.loads(row["slot_toolheads_json"] or "{}")
        except (ValueError, TypeError, IndexError, KeyError):
            toolmap = {}
        # Multi-slot job with no mapping: fail loudly instead of silently
        # printing positional (wrong) tools.
        try:
            n_slots = len(json.loads(row["palette_json"] or "[]"))
        except (ValueError, TypeError):
            n_slots = 0
        if n_slots > 1 and not toolmap:
            _fail(conn, job_id,
                  "Toolhead mapping missing for multi-color job; "
                  "please hard-refresh the page and confirm again.",
                  "slice_failed")
            return
        try:
            if remap_gcode_tools(gcode, toolmap):
                _append_log(conn, job_id, "info",
                            f"Remapped tools per your picks: {toolmap}.")
            else:
                _append_log(conn, job_id, "info",
                            f"Tool mapping is positional {toolmap}; no G-code changes needed.")
        except Exception as exc:
            _fail(conn, job_id, f"Tool remap failed ({exc}).", "slice_failed")
            return
        if first_layer_check:
            try:
                if insert_first_layer_pause(gcode):
                    _append_log(conn, job_id, "info",
                                "First-layer check on: print will pause after layer 1 "
                                "for your approval.")
                else:
                    _append_log(conn, job_id, "warning",
                                "First-layer check on, but this is a single-layer "
                                "print -- no pause inserted.")
            except Exception as exc:
                _fail(conn, job_id,
                      f"Could not add the first-layer check pause ({exc}).",
                      "slice_failed")
                return
        if thumb_bytes and embed_gcode_thumbnails(gcode, thumb_bytes):
            _append_log(conn, job_id, "info",
                        "Embedded model preview thumbnails into G-code.")
        estimates = parse_estimates(output, gcode)
        try:
            if extract_preview_points(gcode, job_dir / "preview_points.npz"):
                _append_log(conn, job_id, "info", "Built color-preview data.")
        except Exception as exc:
            _append_log(conn, job_id, "warning",
                        f"Color preview unavailable: {exc}")
        _set(conn, job_id, status="uploading", gcode_path=str(gcode),
             estimates_json=json.dumps(estimates), claimed_by=None)
        eta = estimates["time_s"]
        _append_log(conn, job_id, "info",
                    f"Sliced OK: {gcode.name} "
                    f"({estimates['filament_g']} g filament"
                    f"{f', ~{int(eta // 60)} min' if eta else ''}). Handing to uploader.")
    else:
        # Verbose failure: exit code + a generous tail of CLI output go into
        # the job log (visible under Details, copyable via "Copy log") so
        # there's enough context to troubleshoot without container access.
        tail = output[-8000:] if len(output) > 8000 else output
        _fail(conn, job_id,
              f"Slicing failed (CLI exit {returncode}):\n{tail}", "slice_failed")


def _fail(conn: sqlite3.Connection, job_id: str, error: str, code: str) -> None:
    _set(conn, job_id, status="failed", error=error, error_code=code, claimed_by=None)
    _append_log(conn, job_id, "error", error)
    log.warning("job %s failed [%s]", job_id, code)


def _release_stale_slicing_claims() -> None:
    """Release 'slicing' jobs still claimed by a previous slicer process.

    If this worker (re)starts while a job sits in status='slicing' with a
    claimed_by like 'slicer-<old pid>', the previous worker is gone and
    the job would sit stuck forever: the API's restart_recovery only runs
    when the *API* container boots, not when the slicer restarts alone.
    Releasing the claim (rather than failing the job) lets this worker
    re-claim and re-slice it within seconds; slicing is idempotent and
    overwrites the partial artifacts. Only slicer-owned claims are
    touched, and only at startup, so a live claim can never be stolen.
    """
    try:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE status='slicing' AND claimed_by LIKE 'slicer-%'"
            ).fetchall()
            for row in rows:
                _set(conn, row["id"], claimed_by=None)
                log.warning("released stale slicing claim on job %s (slicer restarted)",
                            row["id"])
        finally:
            conn.close()
    except Exception:
        log.exception("stale slicing-claim release failed")


def main() -> None:
    for name, path in (("machine profile", MACHINE_PROFILE), ("process profile", PROCESS_PROFILE),
                       ("orca binary", ORCA_BIN)):
        if not Path(path).exists():
            log.error("missing %s: %s -- check the Docker build / env", name, path)
    if not DB_PATH.is_file():
        log.error("jobs DB not found at %s; is DATA_DIR shared with the backend?", DB_PATH)
    else:
        _release_stale_slicing_claims()
    log.info("slicer worker started (db=%s)", DB_PATH)
    while True:
        try:
            conn = _db()
            try:
                job_id = _claim_next(conn)
                if job_id:
                    log.info("claimed job %s", job_id)
                    try:
                        process_job(conn, job_id)
                    except Exception as exc:
                        log.exception("slice crashed for job %s", job_id)
                        try:
                            _fail(conn, job_id,
                                  f"Internal slicer error ({type(exc).__name__}: {exc}).",
                                  "internal")
                        except Exception:
                            pass
            finally:
                conn.close()
        except Exception:
            log.exception("worker loop error")
        time.sleep(3)


if __name__ == "__main__":
    main()
