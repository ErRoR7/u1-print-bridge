# U1 Print Bridge

One button on a phone → multi-color print on the Snapmaker U1. Paste a model
link (or upload a 3MF), check the color→slot mapping,
tap Start print. No slicer knowledge needed.

## Changelog

### v1.0.24 — OrcaSlicer 2.5.3 (2026-11-30)

- **Slicer upgrade:** OrcaSlicer 2.5.2 → 2.5.3 (maintenance release,
  2026-11-28). Fixes a crash slicing projects with unsmoothed adaptive
  layer heights — directly relevant to the bridge's v1.0.23 adaptive
  layer-height feature — a G-code export hang with Staggered inner
  seams, a CLI bug that dropped objects when the bed size changed,
  and slow slicing of assemblies with one large flat part among many
  small ones. The Snapmaker profile tree at v2.5.3 is byte-identical
  to v2.5.2 (verified by diff), so no U1 profile change. Same profile
  mechanism as 2.5.x (sparse-checkout from the v2.5.3 tag); validate
  with a Tower test slice after deploy.
- Frontend asset versions bumped to 1.0.24.

### v1.0.23 — Adaptive layer height (2026-11-28)

- **New per-job override: adaptive layer height.** A checkbox in "More
  print settings" → "Layer height" (off by default) makes the slicer
  worker compute a variable layer-height profile from the model's final
  geometry — thin layers where the surface is nearly flat (domes,
  shallow slopes), full preset height on steep walls — and embed it in
  the 3MF as `Metadata/layer_heights_profile.txt`, the file OrcaSlicer's
  GUI variable-layer-height tool writes (the CLI ignores the
  `adaptive_layer_height` config key but honors the profile). The
  computation ports libslic3r's SlicingAdaptive logic, following the
  MIT-licensed port in u1-maker-hub. Jobs with tree supports get
  `support_style` patched to `tree_hybrid` for that job only (Orca
  refuses variable layer heights with default organic trees). 3MF jobs
  only; STL/OBJ jobs log that the toggle was ignored. The job log
  reports the planned layer range and count, and warns if the slicer
  did not apply the profile.
- Frontend asset versions bumped to 1.0.23.

### v1.0.22 — OrcaSlicer 2.5.2 (2026-11-23)

- **Slicer upgrade:** OrcaSlicer 2.5.1 → 2.5.2 (maintenance release).
  Fixes slicing crashes present since 2.5.0 — including a CLI crash on
  an empty first layer with a prime tower — and STEP files importing
  with faces missing. U1 profile change at this tag: rod clearance now
  uses Snapmaker's own CAD measurements (Height to rod 27.5 → 26 mm,
  Distance to rod 41.2 mm), so print-by-object plates can be refused
  when a 26–27.5 mm object shares a Y band with a later object. Same
  profile mechanism as 2.5.x (sparse-checkout from the v2.5.2 tag);
  validate with a Tower test slice after deploy.
- Frontend asset versions bumped to 1.0.22.

### v1.0.21 — OrcaSlicer 2.5.1 (2026-11-16)

- **Slicer upgrade:** OrcaSlicer 2.5.0 → 2.5.1 (maintenance release,
  Nov 14). Per-nozzle settings can now be copied to every tool of a
  toolchanger (was disabled beyond 2 extruders — directly relevant to
  the 4-toolhead U1), plus prime-tower, CLI flushing-volume and AMF
  security fixes. Same profile mechanism as 2.5.0 (sparse-checkout
  from the v2.5.1 tag); validate with a Tower test slice after deploy.
- Frontend asset versions bumped to 1.0.21.

### v1.0.20 — security & reliability fixes (2026-11-15)

All findings from an independent code review of v1.0.19, fixed:

- **MakerWorld session-cookie leak (High):** model-source routing used a
  substring match on `makerworld.com`, so a crafted link could send your
  session cookie to an attacker's host. Routing now checks the parsed
  hostname (exact domain or subdomain only).
- **Unauthenticated API + SSRF (High):** downloads now validate every URL
  (including redirect hops) against public-IP resolution — RFC1918,
  loopback, link-local and other non-public targets are refused. Optional
  bearer auth: set `BRIDGE_API_TOKEN` to require it on all API routes
  except `/api/health` (the web UI keeps working via an HttpOnly cookie).
- **Filament/material checks bypassed (High):** the confirm endpoint
  overwrote the proposed Spoolman mapping with the frontend's empty
  `slot_spools: {}`, so both pre-print checks always skipped, and the
  slicer ignored the printer's live toolhead data. Confirm now keeps the
  proposed mapping when the caller sends none, the checks fall back to
  the live spool snapshot, and filament profiles use it directly.
- **Slicer build fragility (High):** the Dockerfile now creates the
  Snapmaker profile directory before copying into it, and profile
  flattening fails the build on an unresolved `inherits` instead of
  shipping a half-merged profile with only a warning.
- **Size limits (Medium):** uploads and downloads capped at 200 MB;
  ZIP members are checked against their declared decompressed size
  before unpacking (zip-bomb guard).
- **3MF vertex parsing (Medium):** model XML is now parsed with
  ElementTree (attributes by name, DTDs rejected) instead of a regex
  that required `x=".." y=".." z=".."` in exact order.
- **Stale slicing claim (Medium):** the slicer worker releases `slicing`
  jobs still claimed by a dead slicer process on startup, instead of
  leaving them stuck forever.
- **Converter exposure (Medium):** the compose file no longer publishes
  the converter's unauthenticated port on the host; the API reaches it
  over Compose DNS as before. (Unraid deployment unchanged.)
- **Cache-bust + extensions (Low):** frontend asset versions bumped to
  1.0.20; file pickers and the attach endpoint now accept `.3mf`, `.stl`
  and `.obj`, matching the upload endpoint.

This repo holds the **frontend** (vanilla HTML/CSS/JS, no build step) plus the
**deployment files** (`docker-compose.yml`, `.env.example`). The backend
(FastAPI, in `backend/`) and the slicer worker image (in `slicer/`) are built
alongside — this compose file expects both directories to exist.

## How a print flows (the 5-step story)

1. **Find a model.** Paste a Printables or MakerWorld link,
   or upload a 3MF file you saved yourself. (The old in-app Printables
   search was removed — paste the link from your browser instead.)
2. **The bridge fetches and inspects it.** It downloads the model (MakerWorld
   downloads go through MakerWorld's download API with your session cookie —
   see `.env.example`), reads the color plan from the 3MF, and checks what's
   loaded in the printer slots. (Time and filament estimates are calculated
   during slicing, after you confirm.) Bambu/MakerWorld project files are
   converted to U1 project files first when the converter sidecar is
   configured (see below); without it the original file is used as-is.
3. **You check the colors.** The app shows each color the model needs next to
   the spool that's actually sitting in that printer slot (read live from
   Spoolman): "Slot 1 needs red PLA → printer slot 1 (T0) has red PLA, 245 g
   left ✓". The bridge also auto-maps each color to the closest filament
   actually loaded on the printer (one toolhead per color, good matches only,
   same material preferred) and pre-selects those toolheads for you — just
   review the picks and change any before starting. If a slot doesn't match,
   you can pick a different spool from a list — or physically load the right
   spool and update Spoolman. You can also set quality, scale/copies, and
   force supports on or off here. "More print settings" (collapsed below the
   Start button) holds per-job slicer tweaks — brim, first-layer height /
   speed / temperature, ironing, top layers, infill, walls, seam — plus a
   first-layer check that pauses the print after layer 1 so you can confirm
   it stuck before it continues (see below). A preview panel at the bottom renders an
   isometric preview of the actual sliced toolpath in the colors you mapped,
   so you can see exactly how the print will look before starting. Each model
   color is also listed next to the toolhead you picked, so you can
   double-check the mapping.
4. **Tap Start print.** The bridge slices the model with the Snapmaker U1
   profiles, then verifies each toolhead has *enough* filament *of the right
   material* before anything goes to the printer.
5. **Watch it go.** The print card shows live progress with pause / resume /
   cancel buttons, plus a remaining-time estimate ("Printing — 62% · ~38 min
   left", from the slicer's time estimate and live progress). The sliced
   G-code gets exact 96x96 and 300x300 preview thumbnails spliced in (the
   sizes the U1 touchscreen looks for) so the model picture shows on the
   printer screen, not just in Fluidd. When the print finishes, the bridge
   snaps a photo while the bed is still up (around 99%) so the finished
   model is actually in frame.
6. **Reprint.** Finished, failed, or cancelled jobs get a Reprint button in
   the history — it starts a fresh job from the same source, but you still
   fill out the print details again (not one-click).

## Deploying on Unraid

Install the **Docker Compose** plugin first (one-time, via the Unraid web UI).

**Fresh install** (your `.env` is created from the example; edit it after):

```bash
cd /mnt/user/appdata && \
git clone https://github.com/ErRoR7/u1-print-bridge.git && \
cd u1-print-bridge && \
cp .env.example .env && \
docker compose up -d --build
```

Key `.env` values:
- `PRINTER_URL` — Moonraker on the U1 (default `http://192.168.68.242:7125`).
- `SPOOLMAN_URL` — your Spoolman (default `http://192.168.68.84:7912`).
- `NTFY_TOPIC` — ntfy topic for bridge alerts on your phone
  (default `u1-print-bridge`; subscribe in the ntfy app).

**Update to the latest from GitHub** (safe to re-run; your `.env` is kept):

```bash
cd /mnt/user/appdata && \
cp u1-print-bridge/.env /tmp/pb-env.bak 2>/dev/null; \
rm -rf u1-print-bridge && \
git clone https://github.com/ErRoR7/u1-print-bridge.git && \
cd u1-print-bridge && \
(cp /tmp/pb-env.bak .env 2>/dev/null || cp .env.example .env) && \
docker compose up -d --build
```

Then open `http://<unraid-ip>:8080` on your phone (same Wi-Fi).

## Unraid templates (one-click updates)

Every push to `main` publishes fresh images to GitHub Container Registry
via `.github/workflows/docker-publish.yml` — `ghcr.io/error7/u1-print-bridge-api`
and `ghcr.io/error7/u1-print-bridge-slicer`, tagged `latest` plus the
`VERSION` from `backend/config.py`. The Unraid templates in `unraid/` point
at those images, so updating is a one-click pull instead of a rebuild.

**Install the templates** (one time, straight from GitHub — no repo clone
needed):

```bash
curl -fL -o /boot/config/plugins/dockerMan/templates-user/u1-print-bridge-api.xml \
  https://raw.githubusercontent.com/ErRoR7/u1-print-bridge/main/unraid/u1-print-bridge-api.xml
curl -fL -o /boot/config/plugins/dockerMan/templates-user/u1-print-bridge-slicer.xml \
  https://raw.githubusercontent.com/ErRoR7/u1-print-bridge/main/unraid/u1-print-bridge-slicer.xml
curl -fL -o /boot/config/plugins/dockerMan/templates-user/u1-print-bridge-converter.xml \
  https://raw.githubusercontent.com/ErRoR7/u1-print-bridge/main/unraid/u1-print-bridge-converter.xml
```

Then Docker → Add Container → pick `u1-print-bridge-api`,
`u1-print-bridge-slicer`, and (optional, for Bambu conversion)
`u1-print-bridge-converter` from the template dropdown. Fill in the values
(defaults match this network); both containers MUST map the same Data path.
Tick Autostart on both. The first time, also check the packages are public:
GitHub → ErRoR7 → Packages → each `u1-print-bridge-*` package → Package
settings → Change visibility → Public. Unraid pulls anonymously, so a
private package fails with an unauthorized error.

**Migrate from the compose stack** (keeps your job history):

```bash
cd /mnt/user/appdata/u1-print-bridge
docker compose down
mkdir -p /mnt/user/appdata/u1-print-bridge/data
VOLUME=$(docker volume ls -q | grep -m1 printbridge)
docker run --rm \
  -v "$VOLUME:/from:ro" \
  -v /mnt/user/appdata/u1-print-bridge/data:/to \
  alpine sh -c "cp -a /from/. /to/"
```

Then create both containers from the templates, open the app, and check
`/api/health` is green before removing the old named volume
(`docker volume rm "$VOLUME"`) — only once the new containers have sliced
a job successfully.

**Updates:** Docker tab → Check for updates → Update. To roll back, edit the
container, change `:latest` to a previous version tag (e.g. `:1.0.16`), and
apply. The compose setup in this repo keeps working as a fallback.

## Bambu / MakerWorld conversion (optional)

MakerWorld and Bambu Studio project files carry Bambu printer identity,
G-code blocks, and filament slots the U1 slicer can't use directly. When the
converter sidecar is running, the bridge rewrites those files into U1 project
files (geometry, paint, and extruder mapping preserved) between download and
inspect, so a MakerWorld link just works. The bridge still slices with its
own U1 profiles — the converter's embedded tuning settings are discarded at
slice time, so what you get is the model correctly mapped to the U1's 4
toolheads, not Bambu-tuned print settings.

**Setup:** create the `u1-print-bridge-converter` container from the template
above (or the `converter` service in `docker-compose.yml`). The API template
defaults `CONVERTER_URL` to `http://192.168.68.84:8084` — the converter's
published port on the Unraid host. Its API has no auth, so keep it LAN-only.

**Behavior:**
- Only Bambu project files with **4 or fewer filament colours** are converted.
  Painted models with more than 4 colours have no automatic answer and keep
  the bridge's existing behavior (the inspector rejects extruder indices
  above 4 with a clear message).
- Already-U1 files, bare 3MFs, STLs, and non-Bambu projects skip conversion.
- If the converter is down or errors, the job logs a warning and slices the
  original file — conversion never fails a job.
- `/api/health` shows the converter as `converter`: green when reachable,
  "not configured" when `CONVERTER_URL` is empty.

The converter is upstream `thadius83/bambu-to-snapmaker-u1`
([u1convert.com](https://u1convert.com/)), PolyForm Noncommercial licensed —
personal use only, run as a sidecar, not vendored into this repo.

## Self-test

Open `http://<unraid-ip>:8080/api/health` in a browser (or tap the pill at the
top of the app). You get one entry per service:

- **moonraker (Printer)** — green means the bridge can reach the U1's Moonraker
  and read its state. Red means the printer is unreachable (off, wrong IP, or
  network issue) — prints can't start until this is green.
- **spoolman (Spoolman)** — green means the spool inventory loaded. Red means
  the app can't read what's loaded in the slots; the color-check screen will
  say "spool info unavailable" until this is green.
- **ntfy (Alerts)** — green means bridge notifications are configured and the
  ntfy server is reachable. If `NTFY_TOPIC` is empty this shows as disabled
  (bridge alerts off — the app itself still works fine). It defaults to
  `u1-print-bridge`.
- **converter (Bambu→U1)** — green means the converter sidecar is reachable.
  "not configured" means `CONVERTER_URL` is empty and Bambu conversion is
  off; Bambu files are then used as-is.

## Phone setup

Two free apps, about five minutes, one time:

1. **OctoEverywhere** — already linked to the U1. Printer alerts
   (started / complete / failed / paused, AI failure detection).
2. **ntfy** — install the app and subscribe to the topic you put in
   `NTFY_TOPIC` (e.g. `u1-print-bridge`). Bridge alerts: download failed,
   slicing failed, filament too low for the job, first-layer check (photo of
   layer 1, print paused for your approval), print finished.

## More print settings (v1.0.18)

On the color-check screen, "More print settings" is collapsed by default —
everything in it is optional and defaults to the profile/model setting, so
ignoring it changes nothing. When set, the bridge patches a copy of the
process profile for that job only (the shared U1 profiles are never edited).

- **First layer** — Brim (none / outer / inner+outer) + brim width in mm;
  first-layer height (0.08–0.4 mm), first-layer speed (5–150 mm/s),
  first-layer temperature (150–300 °C, patched into the filament profiles —
  it is a filament setting in OrcaSlicer, not a process setting).
- **Top layer** — Ironing on/off (smooths top surfaces, costs time); top
  shell layers (1–15); top surface pattern (monotonic, monotonic line,
  rectilinear, aligned rectilinear, concentric, Hilbert curve, Archimedean
  chords, octagram spiral).
- **Strength & finish** — Infill % (0–100) and pattern (grid, gyroid, cubic,
  crosshatch, triangles, honeycomb, rectilinear, line, concentric, adaptive
  cubic, lightning); wall loops / perimeters (1–10); seam position (aligned,
  nearest, rear, random).
- **First-layer check** — tick the box and the print pauses automatically
  after layer 1 (the slicer inserts `M400` + `PAUSE` at the layer-1/2
  boundary). The bridge snaps a photo of the bed, sends it to you via ntfy,
  and shows it on the print card with a Resume button. Tap Resume if the
  first layer stuck; tap Cancel if it didn't. If you resume from Fluidd
  instead of the bridge, the banner clears itself. A single-layer print has
  nothing to pause after, so the check is skipped with a note in the log.

All OrcaSlicer setting keys were verified against the upstream Snapmaker U1
profiles and OrcaSlicer v2.4.2 source (`brim_type`, `brim_width`,
`initial_layer_print_height`, `initial_layer_speed`,
`nozzle_temperature_initial_layer`, `ironing_type`, `top_shell_layers`,
`top_surface_pattern`, `sparse_infill_density`, `sparse_infill_pattern`,
`wall_loops`, `seam_position`).

## The color-slot model

The mapping is **positional**: 3MF filament slot N always prints on toolhead
T(N−1) — slot 1 → T0, slot 2 → T1, slot 3 → T2, slot 4 → T3. There is no
software re-mapping of painted colors in v1. The app reads what's actually
loaded on each toolhead straight from the printer (PAXX `print_task_config`,
the same data Fluidd's AFC panel shows) and shows it on the color-check
screen, so you just pick which toolhead prints each color. Spoolman is used
read-only for spool names and remaining grams; naming spool locations
`T0`–`T3` is an optional fallback for firmware without `print_task_config`.

## Notifications split

- **OctoEverywhere** = printer events: print started / complete / failed /
  paused, AI failure detection. (Already linked — nothing to build.)
- **ntfy** = bridge pipeline events: model download failed, slicing failed,
  filament too low for the job, print finished. Configure via `NTFY_TOPIC`
  in `.env`.

## Spoolman is read-only

The bridge only **reads** Spoolman (what's loaded, colors, grams left). The
printer itself tracks and deducts filament usage — the bridge never writes
to Spoolman, so there's exactly one writer and the numbers can't drift.

## Troubleshooting

- **Moonraker shows red / offline.** Check the printer is on and
  `PRINTER_URL` in `.env` matches its IP. PAXX firmware auth status is
  unknown — if Moonraker answers 401, the bridge's health detail will say so
  and credentials will need to be configured (see `backend/README.md`).
- **OrcaSlicer crash during slicing.** The backend retries automatically with
  a minimal-3MF fallback; check the job's "Details" log for what happened.
- **MakerWorld download fails.** MakerWorld only lets logged-in users
  download models. The bridge calls MakerWorld's download API with your
  session cookie (`MAKERWORLD_SESSION_COOKIE` in `.env` — see
  `.env.example` for how to copy it); without one, or with an expired one,
  the job will ask you to download the 3MF in your own browser and use
  "Attach the 3MF file" (or the upload option) — still one button after that.
- **Spoolman locations (optional).** The color-check screen reads loaded
  filaments from the printer itself, so location naming isn't required.
  Naming spool locations `T0`–`T3` is only a fallback for firmware that
  doesn't expose `print_task_config`.
- **Spool info unavailable.** The app shows this when Spoolman can't be
  reached (its health entry will be red). Check `SPOOLMAN_URL` in `.env`.

## Attribution

- Upstream OrcaSlicer (AGPL) v2.5.0 — downloaded at slicer image build time;
  bundles the U1 machine/process/filament profiles used for slicing.
  (Switched from the Snapmaker fork 2026-10-10: the fork's CLI segfaults on
  3MF + --load-settings/--load-filaments.)
- `3mf-to-glb` (MIT) — used for format knowledge in thumbnail/3MF handling.
- Bambu→U1 converter — `thadius83/bambu-to-snapmaker-u1` (PolyForm
  Noncommercial 1.0.0), run as an optional sidecar; see "Bambu / MakerWorld
  conversion" above.
- Spoolman — filament inventory, the source of truth for loaded spools.
- OctoEverywhere — printer notifications and AI failure detection.

## Not in v1

- A print queue (if the printer is busy, the app tells you and you try again
  later — it never interrupts a running print).
- Starting prints from outside the LAN (no remote start without VPN/Tailscale;
  remote *monitoring* is already covered by OctoEverywhere).
- Software re-mapping of brush-painted colors on models with more than 4
  colors — auto-mapping covers up to 4 colors by closest loaded filament;
  painted models over 4 colors still need manual handling.
