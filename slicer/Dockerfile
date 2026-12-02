# Slicer service: headless upstream OrcaSlicer + U1 profiles.
#
# SWITCHED 2026-10-10 from Snapmaker fork to upstream OrcaSlicer:
# - Fork's CLI segfaults on 3MF + --load-settings/--load-filaments (unfixable).
# - Upstream v2.4.0 bundles U1 profiles (PR #14305) and handles 3MFs cleanly.
# - Requires: Application metadata stripped from 3MF (segfault trigger),
#   profiles flattened with inherits REMOVED (2.5.0 rejects --load-settings
#   files that carry inherits), cli_config.json patched with Snapmaker U1
#   (safety check).
#
# Asset verification (2026-10-10, via GitHub API):
#   repo: OrcaSlicer/OrcaSlicer, tag: v2.4.0
#   asset: OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.4.0.AppImage
# Bumped 2026-10-28 to v2.4.2 (maintenance: preset repair, {layer_z}
# prime-tower fix, estimate fix; no CLI changes in release notes).
# NOTE: the v2.4.2 asset name below follows the v2.4.0 pattern but was NOT
# verified against the release assets (same trap as 2026-10-10). curl -fSL
# fails the build loudly on a 404, so a wrong name surfaces at build time.
# Bumped 2026-11-09 to v2.5.0 (bridge v1.0.19): asset name VERIFIED via
# GitHub API (OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.0.AppImage,
# 214571512 bytes, released 2026-11-07). Watch: Bambu process presets now
# default to Grid infill (was Cross Hatch), and Filament-for-Features
# "Default" now uses the object's own filament — validate via Tower test
# slice after deploy.
# Bumped 2026-11-16 to v2.5.1 (bridge v1.0.21): maintenance update on
# 2.5.0, asset name VERIFIED on the release page
# (OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.1.AppImage, released
# 2026-11-14). Toolchanger per-nozzle copy now works beyond 2 tools
# (U1-relevant), plus prime-tower, CLI flushing-volume and AMF security
# fixes. Same 2.5.0 profile mechanism (sparse-checkout at the tag);
# validate via Tower test slice after deploy.
# Bumped 2026-11-23 to v2.5.2 (bridge v1.0.22): maintenance update on
# 2.5.1, asset name VERIFIED on the release page
# (OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.2.AppImage). Fixes slicing
# crashes present since 2.5.0 (incl. a CLI crash on an empty first layer
# with a prime tower) and STEP imports with missing faces. U1 profile
# change at this tag: rod clearance now from Snapmaker's own CAD
# measurements (Height to rod 27.5 -> 26 mm, Distance to rod 41.2 mm) --
# when printing by object, a plate is refused if a 26-27.5 mm object
# shares a Y band with an object printed after it. Same profile
# mechanism (sparse-checkout at the tag); validate via Tower test
# slice after deploy.
# Bumped 2026-11-30 to v2.5.3 (bridge v1.0.24): maintenance update on
# 2.5.2, asset name VERIFIED via release download HEAD 200
# (OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.3.AppImage, released
# 2026-11-28). Fixes a crash slicing projects with unsmoothed adaptive
# layer heights (directly relevant to the bridge's v1.0.23 adaptive
# feature), a G-code export hang with Staggered inner seams, a CLI bug
# that dropped objects when the bed size changed, and slow slicing of
# assemblies with one large flat part. Snapmaker profile tree at
# v2.5.3 is byte-identical to v2.5.2 (verified by diffing the sparse
# checkouts) -- no U1 profile change. Same profile mechanism;
# validate via Tower test slice after deploy.
# 2.5.0 PROFILE CHANGE (2026-11-09): the AppImage no longer ships vendor
# profile JSONs — resources/profiles/<vendor>/ holds assets only, and the
# presets live in binary .opc caches (see docs/HLSD/preset-cache.md).
# The bridge needs JSON (worker.py reads/patches them), so the build
# sparse-checkouts resources/profiles/Snapmaker/ from the OrcaSlicer repo
# at the same tag (v2.5.0) and lays the machine/process/filament JSONs into
# the extracted AppImage's resources/profiles/Snapmaker/. All U1 inherits
# chains resolve inside the Snapmaker tree (verified 2026-11-09: no
# cross-vendor inherits, no missing profiles). The Orca Cloud profile-update
# endpoint (check-version.orcaslicer.com/profile) only serves incremental
# updates and returns "no profiles for this orca_version" for 2.5.0, so it
# cannot supply the base profiles — the source repo is the canonical source.
# flatten() below FAILS the build on any unresolved inherits (v1.0.20): a
# profile that inherits from a missing base used to ship half-merged with
# only a WARN in the log.
#   binary: squashfs-root/bin/orca-slicer (NOT AppRun -- AppRun is the GUI!)
#   profiles: squashfs-root/resources/profiles/Snapmaker/{machine,process,filament}/
FROM python:3.12-slim

ARG ORCA_VERSION=2.5.3
ARG ORCA_TAG=v2.5.3
ARG ORCA_ASSET=OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.3.AppImage

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    ORCA_BIN=/opt/orca/squashfs-root/bin/orca-slicer \
    ORCA_MACHINE_PROFILE=/opt/orca/profiles/machine.json \
    ORCA_PROCESS_PROFILE=/opt/orca/profiles/process.json \
    ORCA_FILAMENT_DIR=/opt/orca/profiles \
    ORCA_DATADIR=/opt/orca/datadir \
    LD_LIBRARY_PATH=/opt/orca/squashfs-root/lib/orca-runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       # X11 / GL stack for xvfb + the extracted AppImage
       libgl1 libopengl0 libegl1 libxkbcommon0 xvfb xauth \
       # Upstream-specific libs
       libglu1-mesa libmspack0 \
       # WebKitGTK + Chromium runtime set (AppImage links these)
       libwebkit2gtk-4.1-0 \
       libgtk-3-0 libnotify4 libnss3 libnspr4 libxss1 libxtst6 \
       libatspi2.0-0 libcups2 libdrm2 libxcomposite1 libxdamage1 \
       libxrandr2 libgbm1 libasound2 libpango-1.0-0 libcairo2 \
       libxfixes3 libx11-xcb1 libxcb-dri3-0 \
       curl ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

# Pillow: resize 3MF thumbnails for G-code embedding (preview on U1 screen).
# python:3.12-slim is EXTERNALLY-MANAGED, so pip needs --break-system-packages.
RUN pip install --no-cache-dir --break-system-packages pillow numpy

# --- Upstream OrcaSlicer AppImage, extracted (no FUSE in containers) ---
RUN curl -fSL -o /tmp/orca.AppImage \
      "https://github.com/OrcaSlicer/OrcaSlicer/releases/download/${ORCA_TAG}/${ORCA_ASSET}" \
    && chmod +x /tmp/orca.AppImage \
    && mkdir -p /opt/orca && cd /opt/orca \
    && /tmp/orca.AppImage --appimage-extract \
    && rm /tmp/orca.AppImage \
    && test -x /opt/orca/squashfs-root/bin/orca-slicer

# --- Snapmaker U1 profile JSONs from the OrcaSlicer source (2.5.0) ---
# 2.5.0 ships no vendor profile JSONs in the AppImage (assets only; presets
# are .opc binary caches). The JSON sources live in the OrcaSlicer repo at
# the same tag. Sparse-checkout just the Snapmaker vendor tree (~3 MB) and
# lay its machine/process/filament JSONs into the extracted AppImage's
# resources/profiles/Snapmaker/, reconstructing the layout 2.4.2 shipped.
# The flatten step below then works unchanged.
# Also copy the vendor manifest (Snapmaker.json) — the CLI enumerates
# vendors from <datadir>/system/<vendor>.json, not from directories.
# PRUNE broken profiles (2026-11-09, verified against v2.5.0): the
# filament/Generic*.json profiles inherit from "Generic <X> @System" (the
# shared filament library, not in the Snapmaker tree) and
# filament/Polymaker/*.json inherits from a missing "PolyTerra PLA @base".
# Any one of these breaks the CLI's whole-vendor inheritance resolution
# ("Failed to load presets for inheritance resolution"), so they are
# removed. The bridge only uses the Snapmaker-branded filaments.
RUN git clone --depth 1 --branch ${ORCA_TAG} --filter=blob:none --sparse \
      https://github.com/OrcaSlicer/OrcaSlicer.git /tmp/orca-src \
    && cd /tmp/orca-src && git sparse-checkout set resources/profiles/Snapmaker \
    && mkdir -p /opt/orca/squashfs-root/resources/profiles/Snapmaker \
    && cp -r /tmp/orca-src/resources/profiles/Snapmaker/machine \
             /tmp/orca-src/resources/profiles/Snapmaker/process \
             /tmp/orca-src/resources/profiles/Snapmaker/filament \
             /opt/orca/squashfs-root/resources/profiles/Snapmaker/ \
    && rm -rf /tmp/orca-src \
    && curl -fSL -o /opt/orca/squashfs-root/resources/profiles/Snapmaker.json \
          "https://raw.githubusercontent.com/OrcaSlicer/OrcaSlicer/${ORCA_TAG}/resources/profiles/Snapmaker.json" \
    && rm -f /opt/orca/squashfs-root/resources/profiles/Snapmaker/filament/Generic*.json \
    && rm -rf /opt/orca/squashfs-root/resources/profiles/Snapmaker/filament/Polymaker \
    && test -f "/opt/orca/squashfs-root/resources/profiles/Snapmaker/machine/Snapmaker U1 (0.4 nozzle).json" \
    && test -f "/opt/orca/squashfs-root/resources/profiles/Snapmaker/process/0.20 Standard @Snapmaker U1 (0.4 nozzle).json" \
    && test -f "/opt/orca/squashfs-root/resources/profiles/Snapmaker/filament/Snapmaker PLA @U1.json"

# --- CLI datadir (2.5.0): system preset bundle for headless slicing ---
# 2.5.0's CLI loads system presets from <datadir>/system/ (NOT from the
# AppImage resources, and NOT from the .opc caches in headless mode).
# Without a datadir the bundle is empty (only "Default Printer/Setting/
# Filament") and --load-settings fails with "Preset was not found in the
# loaded bundle". The datadir mirrors the pruned Snapmaker tree above plus
# the vendor manifest. The worker passes --datadir /opt/orca/datadir.
RUN mkdir -p /opt/orca/datadir/system /opt/orca/datadir/user \
    && cp /opt/orca/squashfs-root/resources/profiles/Snapmaker.json \
          /opt/orca/datadir/system/Snapmaker.json \
    && cp -r /opt/orca/squashfs-root/resources/profiles/Snapmaker \
             /opt/orca/datadir/system/Snapmaker

# --- Patch Bambu CLI safety config with Snapmaker U1 ---
# Upstream's "check printer cli safe params" segfaults if the printer isn't
# in resources/profiles/BBL/cli_config.json. Add U1 with A1-class limits.
RUN python3 - << 'PYEOF'
import json
p = "/opt/orca/squashfs-root/resources/profiles/BBL/cli_config.json"
d = json.load(open(p))
d["printer"]["Snapmaker U1"] = d["printer"]["Bambu Lab A1"]
json.dump(d, open(p, "w"), indent=2)
print("cli_config.json patched with Snapmaker U1")
PYEOF

# --- Flatten U1 profiles (vendor-aware inherits resolution) ---
# Headless CLI cannot resolve "inherits" stubs reliably; flatten to explicit
# profiles. The "inherits" key is DROPPED from the flattened output (2.5.0
# rejects --load-settings files that carry it). Fix the junk
# printer_settings_id Snapmaker committed upstream ("MyToolChanger 0.4
# nozzle - Copy").
RUN mkdir -p /opt/orca/profiles && python3 - << 'PYEOF'
import json
from pathlib import Path

bundle = Path("/opt/orca/squashfs-root/resources/profiles")

def find_profile(name, vendor="Snapmaker"):
    for p in (bundle / vendor).rglob("*.json"):
        try:
            d = json.loads(p.read_text())
            if d.get("name") == name or p.stem == name:
                return p
        except Exception:
            pass
    for p in bundle.rglob("*.json"):
        try:
            d = json.loads(p.read_text())
            if d.get("name") == name or p.stem == name:
                return p
        except Exception:
            pass
    return None

def flatten(src_path, vendor="Snapmaker"):
    d = json.loads(Path(src_path).read_text())
    chain, seen, cur = [d], {d.get("name")}, d
    while cur.get("inherits"):
        pn = cur["inherits"]
        pp = find_profile(pn, vendor)
        if not pp or pn in seen:
            # Fail the build rather than shipping a half-merged profile:
            # an unresolved (or cyclic) inherits used to print a WARN and
            # keep going, leaving the flattened profile missing base keys.
            # All U1 inherits currently resolve inside the Snapmaker tree,
            # so this only fires if a future profile set regresses.
            raise SystemExit(
                f"unresolved inherits '{pn}' in {src_path} -- refusing to "
                "flatten an incomplete profile")
        pd = json.loads(pp.read_text())
        chain.append(pd)
        seen.add(pn)
        cur = pd
    merged = {}
    for c in reversed(chain):
        merged.update(c)
    # 2.5.0: DROP the "inherits" key. The CLI fails to parse a
    # --load-settings file that carries one ("The input preset file is
    # invalid and can not be parsed", return -5). The flattened profile is
    # already fully merged, so nothing is lost. (2.4.2 tolerated inherits
    # here for system-name resolution; the explicit printer_settings_id /
    # compatible_printers fields set below cover that check instead.)
    merged.pop("inherits", None)
    # KEEP instantiation fix
    merged["instantiation"] = "true"
    merged["from"] = "user"
    # 2.5.0: fdm_filament_common.json sets filament_settings_id to [''] (a
    # list holding an empty string). The worker derives filament_settings_id
    # as name + _T<slot> and would render "['']_T0". Normalize to the
    # profile name so the worker's fallback produces the 2.4.2 behaviour.
    if merged.get("type") == "filament":
        fsid = merged.get("filament_settings_id")
        if not isinstance(fsid, str) or not fsid.strip():
            merged["filament_settings_id"] = merged.get("name", "")
        # 2.5.0: U1 filaments declare bed_type ['Hot Plate'], which is not
        # a valid curr_bed_type enum value, so the CLI defaults to Cool
        # Plate and rejects the filament ("Cool Plate does not support
        # filament 1", return -61). The U1's plate is a heated PEI plate
        # (machine default_bed_type is 'Textured PEI Plate'): remap Hot
        # Plate to it, carrying the hot-plate temps across.
        bt = merged.get("bed_type")
        if isinstance(bt, list) and bt == ["Hot Plate"]:
            merged["bed_type"] = ["Textured PEI Plate"]
            for src, dst in (("hot_plate_temp", "textured_plate_temp"),
                             ("hot_plate_temp_initial_layer", "textured_plate_temp_initial_layer")):
                if merged.get(src) is not None:
                    merged[dst] = merged[src]
    return merged

B = bundle / "Snapmaker"
# NOTE (2026-10-10): exact upstream v2.4.0 filenames verified against the
# extracted AppImage bundle. "0.20 Standard ..." has NO "mm"; there is no
# "Generic ABS/ASA @U1 base.json" -- use the Snapmaker ABS/ASA profiles.
jobs = {
    "machine.json": B / "machine" / "Snapmaker U1 (0.4 nozzle).json",
    "process.json": B / "process" / "0.20 Standard @Snapmaker U1 (0.4 nozzle).json",
    "filament_PLA.json": B / "filament" / "Snapmaker PLA @U1.json",
    "filament_PETG.json": B / "filament" / "Snapmaker PETG @U1.json",
    "filament_ABS.json": B / "filament" / "Snapmaker ABS @U1.json",
    "filament_ASA.json": B / "filament" / "Snapmaker ASA @U1.json",
    # Quality presets for the UI quality picker (process.json stays the default).
    "process_draft.json": B / "process" / "0.28 Extra Draft @Snapmaker U1 (0.4 nozzle).json",
    "process_standard.json": B / "process" / "0.20 Standard @Snapmaker U1 (0.4 nozzle).json",
    "process_fine.json": B / "process" / "0.12 Fine @Snapmaker U1 (0.4 nozzle).json",
    "process_extrafine.json": B / "process" / "0.08 Extra Fine @Snapmaker U1 (0.4 nozzle).json",
}
# These three are load-bearing for --load-settings/--load-filaments: fail the
# build loudly if a source profile is missing instead of silently skipping it
# (a skipped write only surfaces later as "can not find setting file" on the
# printer host, which is exactly the 2026-10-10 exit-253 failure).
REQUIRED = {"machine.json", "process.json", "filament_PLA.json"}
out = Path("/opt/orca/profiles")
missing_required = []
for name, src in jobs.items():
    if not src.exists():
        print(f"  WARN: missing {src}, skipping")
        if name in REQUIRED:
            missing_required.append(name)
        continue
    flat = flatten(src)
    # Fix junk printer_settings_id committed upstream
    if flat.get("name") == "Snapmaker U1 (0.4 nozzle)":
        flat["printer_settings_id"] = "Snapmaker U1 (0.4 nozzle)"
    # Ensure process compat check passes (system name resolution)
    if name == "process.json" or name.startswith("process_"):
        cp = flat.get("compatible_printers") or []
        for v in ("Snapmaker U1 (0.4 nozzle)", "SM_U1", "fdm_U1"):
            if v not in cp:
                cp.append(v)
        flat["compatible_printers"] = cp
        # 2.5.0: pin the plate to the U1's heated PEI plate. The CLI
        # defaults to Cool Plate, which the U1 filaments do not support.
        flat["curr_bed_type"] = "Textured PEI Plate"
    (out / name).write_text(json.dumps(flat, indent=2))
    print(f"  {name}: {len(flat)} keys")
if missing_required:
    raise SystemExit(f"missing required profiles: {missing_required}")
PYEOF

COPY worker.py /slicer/worker.py

# Run as non-root (UID 99 / GID 100 matches Unraid's nobody:users appdata ownership).
# HOME=/tmp lets xvfb/fontconfig/OrcaSlicer write temp/cache files without root.
ENV HOME=/tmp
RUN (useradd --no-log-init -u 99 -g 100 -m -s /bin/sh appuser \
     || useradd --no-log-init -r -g users -m -s /bin/sh appuser) \
    && mkdir -p /data \
    && chown -R appuser:users /opt/orca/datadir /opt/orca/profiles /slicer /data

USER appuser:users

CMD ["python", "/slicer/worker.py"]
