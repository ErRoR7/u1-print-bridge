"""Tests for the adaptive layer height port in slicer/worker.py (v1.0.23).

The profile math ports libslic3r's SlicingAdaptive (via u1-maker-hub):
thin layers where the surface is nearly flat, full preset height on
steep walls, written into the 3MF as Metadata/layer_heights_profile.txt.
"""
import importlib.util
import json
import math
import zipfile
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parent.parent.parent / "slicer" / "worker.py"

# "standard"-like preset: 0.2 first layer, 0.2 base, nozzle min 0.08.
LIMITS = {"first": 0.2, "base": 0.2, "min": 0.08, "max": 0.2}


@pytest.fixture()
def worker():
    spec = importlib.util.spec_from_file_location("slicer_worker", WORKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_3mf(path, verts, tris, object_id=2):
    vxml = "".join(
        '<vertex x="%.4f" y="%.4f" z="%.4f"/>' % v for v in verts)
    txml = "".join(
        '<triangle v1="%d" v2="%d" v3="%d"/>' % t for t in tris)
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US"><resources>'
        '<object id="%d" type="model"><mesh><vertices>%s</vertices>'
        '<triangles>%s</triangles></mesh></object>'
        '</resources><build><item objectid="%d"/></build></model>'
        % (object_id, vxml, txml, object_id))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", model)
    return path


def _box(size=20.0):
    s = size
    verts = [(0, 0, 0), (s, 0, 0), (s, s, 0), (0, s, 0),
             (0, 0, s), (s, 0, s), (s, s, s), (0, s, s)]
    tris = [(0, 2, 1), (0, 3, 2),      # bottom
            (4, 5, 6), (4, 6, 7),      # top
            (0, 1, 5), (0, 5, 4),      # front
            (3, 7, 6), (3, 6, 2),      # back
            (0, 4, 7), (0, 7, 3),      # left
            (1, 2, 6), (1, 6, 5)]      # right
    return verts, tris


def _hemisphere(radius=10.0, rings=8, segs=24):
    """Open-bottom hemisphere: pole at z=radius, equator ring at z=0."""
    verts = [(0.0, 0.0, radius)]
    for k in range(1, rings + 1):
        phi = (math.pi / 2) * k / rings
        z = radius * math.cos(phi)
        r = radius * math.sin(phi)
        for j in range(segs):
            theta = 2 * math.pi * j / segs
            verts.append((r * math.cos(theta), r * math.sin(theta), z))
    tris = []
    for j in range(segs):
        tris.append((0, 1 + j, 1 + (j + 1) % segs))
    for k in range(1, rings):
        a0 = 1 + (k - 1) * segs
        b0 = 1 + k * segs
        for j in range(segs):
            j1 = (j + 1) % segs
            tris.append((a0 + j, b0 + j, b0 + j1))
            tris.append((a0 + j, b0 + j1, a0 + j1))
    return verts, tris


def _heights(plan):
    layers = plan["layers"]
    return [layers[i + 1] - layers[i] for i in range(len(layers) - 1)]


def test_cube_profile_is_uniform(worker, tmp_path):
    src = _write_3mf(tmp_path / "cube.3mf", *_box(20.0))
    dst = tmp_path / "cube_adaptive.3mf"
    plan = worker.write_adaptive_3mf(src, dst, 0, dict(LIMITS))
    assert plan is not None
    # Vertical walls allow the thickest layer everywhere: every planned
    # height is the max, and the layer count matches the fixed-height one.
    assert all(h == pytest.approx(LIMITS["max"], abs=1e-6)
               for h in _heights(plan))
    assert plan["max"] == pytest.approx(LIMITS["max"])
    assert len(plan["layers"]) == plan["fixed_count"]
    # The profile file is embedded, numbered as Orca object 1.
    with zipfile.ZipFile(dst) as zf:
        assert worker.LAYER_HEIGHTS_PROFILE in zf.namelist()
        text = zf.read(worker.LAYER_HEIGHTS_PROFILE).decode()
    assert text.startswith("object_id=1|0.000000;0.200000;")


def test_dome_profile_thins_toward_top(worker, tmp_path):
    src = _write_3mf(tmp_path / "dome.3mf", *_hemisphere(10.0))
    dst = tmp_path / "dome_adaptive.3mf"
    plan = worker.write_adaptive_3mf(src, dst, 0, dict(LIMITS))
    assert plan is not None
    # The dome's shallow top forces layers thinner than the preset...
    assert plan["min"] < LIMITS["base"]
    # ...so the same height takes more layers than fixed-height slicing.
    assert len(plan["layers"]) > plan["fixed_count"]
    # And the thinning is at the top: layers above z=7.5 are on average
    # thinner than layers below z=2.5 (steep near the equator).
    layers = plan["layers"]
    low = [h for z, h in zip(layers, _heights(plan)) if z < 2.5]
    high = [h for z, h in zip(layers, _heights(plan)) if z > 7.5]
    assert low and high
    assert sum(high) / len(high) < sum(low) / len(low)


def test_nothing_to_adapt_returns_none(worker, tmp_path):
    # A 0.1mm sliver is thinner than the first layer: no profile.
    verts, tris = _box(20.0)
    verts = [(x, y, z * 0.005) for x, y, z in verts]  # 0.1mm tall
    src = _write_3mf(tmp_path / "flat.3mf", verts, tris)
    dst = tmp_path / "flat_adaptive.3mf"
    assert worker.write_adaptive_3mf(src, dst, 0, dict(LIMITS)) is None
    assert not dst.exists()


def test_adaptive_limits_from_profiles(worker, tmp_path, monkeypatch):
    proc = tmp_path / "process.json"
    proc.write_text(json.dumps(
        {"layer_height": "0.24", "initial_layer_print_height": "0.3"}))
    machine = tmp_path / "machine.json"
    machine.write_text(json.dumps({"min_layer_height": ["0.06"]}))
    monkeypatch.setattr(worker, "MACHINE_PROFILE", str(machine))
    limits = worker._adaptive_limits(str(proc))
    assert limits == {"first": 0.3, "base": 0.24, "min": 0.06, "max": 0.24}
    # Missing machine profile -> 0.08 nozzle-minimum fallback.
    monkeypatch.setattr(worker, "MACHINE_PROFILE", str(tmp_path / "nope.json"))
    assert worker._adaptive_limits(str(proc))["min"] == 0.08
    # No layer heights in the process profile -> None.
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"layer_height": "0"}))
    assert worker._adaptive_limits(str(bad)) is None


def test_tree_hybrid_patch(worker, tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    proc = tmp_path / "process.json"
    proc.write_text(json.dumps(
        {"enable_support": "1", "support_type": "tree(auto)",
         "support_style": "default", "layer_height": "0.2"}))
    out = worker._profile_with_tree_hybrid(job_dir, str(proc))
    assert out != str(proc)
    patched = json.loads(Path(out).read_text())
    assert patched["support_style"] == "tree_hybrid"
    # The shared profile on disk is never mutated.
    assert json.loads(proc.read_text())["support_style"] == "default"


def test_tree_hybrid_not_needed(worker, tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    off = tmp_path / "off.json"
    off.write_text(json.dumps(
        {"enable_support": "0", "support_type": "tree(auto)"}))
    assert worker._profile_with_tree_hybrid(job_dir, str(off)) == str(off)
    normal = tmp_path / "normal.json"
    normal.write_text(json.dumps(
        {"enable_support": "1", "support_type": "normal"}))
    assert worker._profile_with_tree_hybrid(job_dir, str(normal)) == str(normal)
    already = tmp_path / "already.json"
    already.write_text(json.dumps(
        {"enable_support": "1", "support_type": "tree(auto)",
         "support_style": "tree_hybrid"}))
    assert worker._profile_with_tree_hybrid(job_dir, str(already)) == str(already)


def test_layers_applied(worker, tmp_path):
    plan = {"layers": [0.2, 0.35, 0.55, 0.8]}
    good = tmp_path / "good.gcode"
    good.write_text("; header\n;Z:0.2\n;Z:0.35\n;Z:0.55\n;Z:0.8\n")
    assert worker.layers_applied(good, plan) is True
    uniform = tmp_path / "uniform.gcode"
    uniform.write_text(";Z:0.2\n;Z:0.4\n;Z:0.6\n;Z:0.8\n")
    assert worker.layers_applied(uniform, plan) is False
    # No ;Z: markers at all: nothing to check against, assumed applied.
    bare = tmp_path / "bare.gcode"
    bare.write_text("G1 X10 Y10 E1\n")
    assert worker.layers_applied(bare, plan) is True
