"""Runs inside Blender. Called by bh.py; usable directly:

    blender -b scene.blend --python-exit-code 1 -P blender_job.py -- stats
    blender -b scene.blend --python-exit-code 1 -P blender_job.py -- render --out renders/shot01 --preview

Renders are always PNG frames (frame_0001.png ...). bh.py encodes them, so output
does not depend on Blender's changing video settings.
"""

import argparse
import json
import sys
from pathlib import Path

import bpy


def engine_id(name):
    """Map eevee/cycles/workbench to whatever this Blender version calls it."""
    available = [i.identifier for i in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
    wanted = {
        "eevee": ["BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"],  # 5.x and 4.2-4.x
        "cycles": ["CYCLES"],
        "workbench": ["BLENDER_WORKBENCH"],
    }[name]
    for ident in wanted:
        if ident in available:
            return ident
    raise SystemExit(f"render engine {name} not available; this Blender offers {available}")


def parse_frames(text, scene):
    if not text:
        return scene.frame_start, scene.frame_end
    a, _, b = text.partition("-")
    try:
        start, end = int(a), int(b or a)
    except ValueError:
        raise SystemExit(f"--frames expects START-END such as 1-120, got {text}")
    if end < start:
        raise SystemExit(f"--frames: the end ({end}) is before the start ({start})")
    return start, end


def parse_size(text):
    w, _, h = text.lower().partition("x")
    try:
        w, h = int(w), int(h)
    except ValueError:
        raise SystemExit(f"--res expects WIDTHxHEIGHT such as 1920x1080, got {text}")
    if not (16 <= w <= 16384 and 16 <= h <= 16384):
        raise SystemExit(f"--res is out of range (16 to 16384 per side), got {text}")
    return w, h


def problems(scene):
    """Things that make a render fail or come out wrong, found before any time is spent rendering."""
    found = []
    if not scene.camera:
        found.append("no active camera: nothing can be rendered")
    if scene.frame_end < scene.frame_start:
        found.append("the frame range ends before it starts")
    lights = [o for o in scene.objects if o.type == "LIGHT" and not o.hide_render]
    lit_world = world_gives_light(scene.world)
    emitters = any(n.type == "EMISSION" or (n.type == "BSDF_PRINCIPLED" and n.inputs.get("Emission Strength")
                                             and n.inputs["Emission Strength"].default_value > 0
                                             and tuple(n.inputs["Emission Color"].default_value)[:3] != (0, 0, 0))
                   for m in bpy.data.materials if m.use_nodes and m.node_tree for n in m.node_tree.nodes)
    if not lights and not lit_world and not emitters:
        found.append("no lights, HDRI or glowing materials: the render will be black")
    missing = [i.name for i in bpy.data.images if i.source == "FILE" and i.filepath
               and not i.packed_file and not Path(bpy.path.abspath(i.filepath)).exists()]
    if missing:
        found.append("image files not found (pink or black surfaces): " + ", ".join(missing[:8]))
    shown = {"MESH", "CURVE", "CURVES", "SURFACE", "FONT", "META", "VOLUME", "POINTCLOUD", "GREASEPENCIL", "GPENCIL"}
    if not any((o.type in shown or (o.type == "EMPTY" and o.instance_collection)) and not o.hide_render
               for o in scene.objects):
        found.append("nothing visible to render")
    return found


def world_gives_light(world):
    """True unless the world is plainly black: an HDRI, a sky, or a background with colour and strength."""
    if not world:
        return False
    tree = world.node_tree if getattr(world, "use_nodes", True) else None
    if not tree:
        return max(tuple(world.color)[:3]) > 0
    for n in tree.nodes:
        if n.type in {"TEX_ENVIRONMENT", "TEX_SKY"}:
            return True
        if n.type == "BACKGROUND":
            color, strength = n.inputs["Color"], n.inputs["Strength"]
            if (strength.is_linked or strength.default_value > 0) and \
                    (color.is_linked or max(tuple(color.default_value)[:3]) > 0.001):
                return True
    return False


def write_manifest(out, data):
    (out / "bh_render.json").write_text(json.dumps(data), encoding="utf-8")


def read_manifest(out):
    try:
        data = json.loads((out / "bh_render.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def stats(_args):
    scene = bpy.context.scene
    r = scene.render
    objs = []
    for o in scene.objects:
        row = {"name": o.name, "type": o.type, "location": [round(v, 3) for v in o.location],
               "hidden_render": o.hide_render}
        if o.type == "MESH":
            row["polys"] = len(o.data.polygons)
            row["materials"] = [s.material.name for s in o.material_slots if s.material]
        if o.parent:
            row["parent"] = o.parent.name
        if o.animation_data and o.animation_data.action:
            row["action"] = o.animation_data.action.name
        objs.append(row)
    world = scene.world
    out = {
        "blender": bpy.app.version_string,
        "file": bpy.data.filepath or None,
        "problems": problems(scene),
        "engine": r.engine,
        "resolution": [r.resolution_x, r.resolution_y, r.resolution_percentage],
        "fps": r.fps / r.fps_base,
        "frames": [scene.frame_start, scene.frame_end],
        "camera": scene.camera.name if scene.camera else None,
        "film_transparent": r.film_transparent,
        "world_nodes": [n.type for n in world.node_tree.nodes] if world and world.use_nodes else [],
        "counts": {"objects": len(scene.objects), "polys": sum(o.get("polys", 0) for o in objs),
                   "materials": len(bpy.data.materials), "images": len(bpy.data.images)},
        "objects": objs,
    }
    print("BH_JSON " + json.dumps(out))


def render(a):
    scene = bpy.context.scene
    r = scene.render
    if not scene.camera:
        raise SystemExit("scene has no active camera")
    r.engine = engine_id(a.engine)
    if a.res:
        r.resolution_x, r.resolution_y = parse_size(a.res)
    r.resolution_percentage = a.percent or (50 if a.preview else 100)
    samples = a.samples or (16 if a.preview else None)
    if samples:
        if r.engine == "CYCLES":
            scene.cycles.samples = samples
        elif r.engine.startswith("BLENDER_EEVEE"):
            scene.eevee.taa_render_samples = samples
    if a.fps:
        r.fps, r.fps_base = a.fps, 1.0
    r.film_transparent = a.transparent
    for name in filter(None, (a.hide or "").split(",")):  # e.g. the floor, for a cutout over other layers
        obj = scene.objects.get(name.strip())
        if not obj:
            raise SystemExit(f"--hide: no object named {name.strip()}")
        obj.hide_render = True
    settings = r.image_settings
    settings.file_format = "PNG"
    settings.color_mode = "RGBA" if a.transparent else "RGB"
    settings.color_depth = "8"
    r.use_file_extension = True
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    # bh_render.json says what this folder is meant to hold, so `bh.py encode` and `sheet` can tell a finished
    # render from one that stopped early, and skip frames left by an older, longer render.
    size = [r.resolution_x * r.resolution_percentage // 100, r.resolution_y * r.resolution_percentage // 100]
    note = {"fps": r.fps / r.fps_base, "size": size, "transparent": a.transparent, "engine": r.engine,
            "complete": False}
    if a.stills:
        try:
            frames = [int(f) for f in a.stills.split(",") if f.strip()]
        except ValueError:
            raise SystemExit(f"--stills expects frame numbers such as 1,60,120, got {a.stills}")
        if not frames:
            raise SystemExit("--stills needs at least one frame number")
        write_manifest(out, dict(note, stills=frames))
        for f in frames:
            scene.frame_set(f)
            r.filepath = str(out / f"frame_{f:04d}")
            bpy.ops.render.render(write_still=True)
        write_manifest(out, dict(note, stills=frames, complete=True))
    else:
        start, end = parse_frames(a.frames, scene)
        # A --frames run that continues an unfinished render of the same shot keeps the whole range on record.
        old = read_manifest(out)
        span = [start, end]
        try:
            same = (not old.get("stills") and [old["size"], old["transparent"]] == [size, a.transparent]
                    and abs(old["fps"] - note["fps"]) < 0.001)
            if a.frames and same and start <= old["frames"][1] + 1 and end >= old["frames"][0] - 1:
                span = [min(start, old["frames"][0]), max(end, old["frames"][1])]
        except (KeyError, IndexError, TypeError):
            pass
        write_manifest(out, dict(note, frames=span))
        scene.frame_start, scene.frame_end = start, end
        r.filepath = str(out / "frame_####")
        bpy.ops.render.render(animation=True)
        frames = list(range(start, end + 1))
        write_manifest(out, dict(note, frames=span, complete=True))
    print("BH_JSON " + json.dumps({
        "out": str(out), "frames": frames if a.stills else [frames[0], frames[-1]], "engine": r.engine,
        "size": [r.resolution_x * r.resolution_percentage // 100, r.resolution_y * r.resolution_percentage // 100],
        "fps": r.fps / r.fps_base, "transparent": a.transparent,
    }))


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(prog="blender_job.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats").set_defaults(fn=stats)
    p = sub.add_parser("render")
    p.add_argument("--out", required=True)
    p.add_argument("--preview", action="store_true", help="50%% size and 16 samples unless set")
    p.add_argument("--engine", choices=["eevee", "cycles", "workbench"], default="eevee")
    p.add_argument("--res", help="WIDTHxHEIGHT, e.g. 1920x1080")
    p.add_argument("--percent", type=int)
    p.add_argument("--samples", type=int)
    p.add_argument("--fps", type=int)
    p.add_argument("--frames", help="START-END, default the scene range")
    p.add_argument("--stills", help="comma-separated frames to render as stills, e.g. 1,60,120")
    p.add_argument("--transparent", action="store_true", help="transparent film, RGBA PNG")
    p.add_argument("--hide", help="comma-separated object names to leave out of this render")
    p.set_defaults(fn=render)
    a = ap.parse_args(argv)
    a.fn(a)


main()
