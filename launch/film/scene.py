"""The turntable film, built and rendered in headless Blender.

blender -b --python launch/film/scene.py -- TEXTURES OUT [--frames 0,40,200 | --range 0:901] [--samples 32] [--scale 100] [--gpu]
"""

import argparse
import colorsys
import json
import math
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import bpy
from mathutils import Euler, Matrix, Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timeline as T

SAMPLES = 32


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("textures", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--frames")
    ap.add_argument("--samples", type=int, default=SAMPLES)
    ap.add_argument("--range")
    ap.add_argument("--scale", type=int, default=100)
    ap.add_argument("--gpu", action="store_true")
    return ap.parse_args(sys.argv[sys.argv.index("--") + 1 :])


def reset_scene(fps, end_frame):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps, scene.frame_start, scene.frame_end = fps, 0, end_frame
    return scene


IN = {ch["new"]: ch for ch in T.CHANGES}
OUT = {ch["old"]: ch for ch in T.CHANGES}
FIRST, LOGO = T.CHANGES[0]["old"], T.CHANGES[-1]["new"]
LAST = IN[LOGO]
LOCK_OFF = OUT["d"]["lift"]
SHOTS = dict(T.SHOTS)
HOVER = T.CLICK - 0.14

# ---------------------------------------------------------------- materials


def srgb(h: str) -> tuple:
    c = [int(h[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    return (*[x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c], 1)


def principled(name: str, color="#808080", rough=0.5, metal=0.0, coat=0.0, bump=0.0, scale=400.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    n = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    n.inputs["Base Color"].default_value = srgb(color)
    n.inputs["Roughness"].default_value = rough
    n.inputs["Metallic"].default_value = metal
    n.inputs["Coat Weight"].default_value = coat
    n.inputs["Coat Roughness"].default_value = 0.08
    if bump:
        t = m.node_tree
        noise, b, tc = (
            t.nodes.new("ShaderNodeTexNoise"),
            t.nodes.new("ShaderNodeBump"),
            t.nodes.new("ShaderNodeTexCoord"),
        )
        noise.inputs["Scale"].default_value = scale
        b.inputs["Strength"].default_value = bump
        b.inputs["Distance"].default_value = 0.004
        t.links.new(tc.outputs["Object"], noise.inputs["Vector"])
        t.links.new(noise.outputs[0], b.inputs["Height"])
        t.links.new(b.outputs["Normal"], n.inputs["Normal"])
    return m, n


def emissive(name: str, strength: float, gloss=True):
    """A screen: its picture glows, with a sheet of glass over it."""
    m, n = principled(name, "#050505", 0.12 if gloss else 0.55)
    img = m.node_tree.nodes.new("ShaderNodeTexImage")
    img.interpolation = "Cubic"
    m.node_tree.links.new(img.outputs["Color"], n.inputs["Emission Color"])
    n.inputs["Specular IOR Level"].default_value = 0.5 if gloss else 0.08
    n.inputs["Emission Strength"].default_value = strength
    return m, img


def materials(body_color="#a99d89", brass_color="#d79a3c"):
    """Shared finishes for the deck and room."""
    BODY, body = principled("champagne anodised aluminium", body_color, 0.37, 0.72, bump=0.008, scale=330)
    body.inputs["Anisotropic"].default_value = 0.38

    METAL, metal = principled("turned steel", "#d9d6cf", 0.245, metal=1.0)
    metal.inputs["Anisotropic"].default_value = 0.3
    DARK, _ = principled("dark", "#1b1917", 0.5, bump=0.008, scale=300)
    BRASS, _ = principled("brass", brass_color, 0.245, metal=1.0)
    RUBBER, _ = principled("rubber", "#0c0c0c", 0.75)
    WALL, _ = principled("felt", "#292723", 0.9, bump=0.008, scale=95)
    TABLE, wood = principled("walnut", "#2e241d", 0.42, coat=0.13)
    tree = TABLE.node_tree
    grain = tree.nodes.new("ShaderNodeTexNoise")
    stretch = tree.nodes.new("ShaderNodeVectorMath")
    stretch.operation = "MULTIPLY"
    stretch.inputs[1].default_value = (0.45, 12, 16)
    tree.links.new(tree.nodes.new("ShaderNodeTexCoord").outputs["Object"], stretch.inputs[0])
    tree.links.new(stretch.outputs[0], grain.inputs["Vector"])
    grain.inputs["Detail"].default_value = 4
    grain.inputs["Distortion"].default_value = 0.4
    stain = tree.nodes.new("ShaderNodeValToRGB")
    for elem, pos, colour in zip(stain.color_ramp.elements, (0.26, 0.74), ("#21120c", "#835031"), strict=True):
        elem.position, elem.color = pos, srgb(colour)
    tree.links.new(grain.outputs["Fac"], stain.inputs[0])
    tree.links.new(stain.outputs[0], wood.inputs["Base Color"])
    return SimpleNamespace(body=BODY, metal=METAL, dark=DARK, brass=BRASS, rubber=RUBBER, wall=WALL, wood=TABLE)


def image(p: Path):
    return bpy.data.images.load(str(p), check_existing=True)


def vinyl(name: str, tex: Path):
    """Printed sleeve under a clear lacquer with a circumferential cutting direction."""
    m, n = principled(f"vinyl-{name}", "#14110d", 0.23, metal=0.18, coat=0.23)
    t = m.node_tree
    N = t.nodes.new
    tc, sep, ln = N("ShaderNodeTexCoord"), N("ShaderNodeSeparateXYZ"), N("ShaderNodeVectorMath")
    flat = N("ShaderNodeCombineXYZ")
    ln.operation = "LENGTH"
    t.links.new(tc.outputs["Object"], sep.inputs[0])
    t.links.new(sep.outputs["X"], flat.inputs["X"])
    t.links.new(sep.outputs["Y"], flat.inputs["Y"])
    t.links.new(flat.outputs[0], ln.inputs[0])
    img, uv = N("ShaderNodeTexImage"), N("ShaderNodeMapping")
    img.image, img.extension = image(tex), "EXTEND"
    uv.inputs["Location"].default_value = (0.5, 0.5, 0)
    uv.inputs["Scale"].default_value = (0.5 / R, 0.5 / R, 1)
    t.links.new(flat.outputs[0], uv.inputs["Vector"])
    t.links.new(uv.outputs[0], img.inputs["Vector"])
    t.links.new(img.outputs["Color"], n.inputs["Base Color"])
    tangent = N("ShaderNodeTangent")
    tangent.direction_type, tangent.axis = "RADIAL", "Z"
    t.links.new(tangent.outputs[0], n.inputs["Tangent"])
    n.inputs["Anisotropic"].default_value = 0.82
    # Scatter across the grooves. The lobe carries the sheen when the
    # camera is too far away to resolve individual cuts in the lacquer.
    n.inputs["Anisotropic Rotation"].default_value = 0.25
    n.inputs["Coat Roughness"].default_value = 0.31
    # Leave the centre label uncut; vary groove gloss slowly across the side.
    mul, sine, mask, gap = N("ShaderNodeMath"), N("ShaderNodeMath"), N("ShaderNodeMapRange"), N("ShaderNodeMath")
    mul.operation, sine.operation, gap.operation = "MULTIPLY", "SINE", "MULTIPLY"
    mul.inputs[1].default_value = 730
    t.links.new(ln.outputs["Value"], mul.inputs[0])
    t.links.new(mul.outputs[0], sine.inputs[0])
    mask.inputs["From Min"].default_value, mask.inputs["From Max"].default_value = 0.47, 0.50
    t.links.new(ln.outputs["Value"], mask.inputs["Value"])
    t.links.new(sine.outputs[0], gap.inputs[0])
    t.links.new(mask.outputs[0], gap.inputs[1])
    noise = N("ShaderNodeTexNoise")
    noise.noise_dimensions = "1D"
    noise.inputs["Scale"].default_value = 46
    t.links.new(ln.outputs["Value"], noise.inputs["W"])
    rough = N("ShaderNodeMapRange")
    rough.inputs["To Min"].default_value, rough.inputs["To Max"].default_value = 0.20, 0.38
    t.links.new(noise.outputs["Fac"], rough.inputs["Value"])
    t.links.new(rough.outputs[0], n.inputs["Roughness"])
    b = N("ShaderNodeBump")
    b.inputs["Strength"].default_value, b.inputs["Distance"].default_value = 0.067, 0.002
    t.links.new(gap.outputs[0], b.inputs["Height"])
    t.links.new(b.outputs["Normal"], n.inputs["Normal"])
    t.links.new(b.outputs["Normal"], n.inputs["Coat Normal"])
    return m


# ---------------------------------------------------------------- geometry

R = 1.5  # record radius
C = Vector((-0.55, 0.18, 0))  # spindle
TOP = 0.80  # height of the deck's top plate
PLAT = TOP + 0.16  # top of the slipmat
P = Vector((1.72, 1.18, TOP))  # tonearm pivot
ARM = 2.30


def finish(o, mat, bevel=0.0, seg=4, smooth=True):
    o.data.materials.append(mat)
    if bevel:
        b = o.modifiers.new("bevel", "BEVEL")
        b.width, b.segments, b.limit_method, b.angle_limit = bevel, seg, "ANGLE", math.radians(35)
    if smooth:
        for p in o.data.polygons:
            p.use_smooth = True
        if bevel:
            o.modifiers.new("machined faces", "WEIGHTED_NORMAL").keep_sharp = True
        o.data.set_sharp_from_angle(angle=math.radians(35))
    return o


def cyl(name, r, h, loc, mat, bevel=0.0, parent=None, r2=None, v=160, rot=(0, 0, 0)):
    bpy.ops.mesh.primitive_cone_add(
        vertices=v, radius1=r, radius2=r if r2 is None else r2, depth=h, location=loc, rotation=rot
    )
    o = finish(bpy.context.object, mat, bevel)
    o.name, o.parent = name, parent
    return o


def mesh(name, verts, faces, mat, bevel=0.0, parent=None):
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts, [], faces)
    me.update()
    o = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(o)
    o.parent = parent
    return finish(o, mat, bevel)


def block(name, size, loc, mat, bevel=0.0, parent=None):
    x, y, z = (s / 2 for s in size)
    o = mesh(
        name,
        [(i, j, k) for i in (-x, x) for j in (-y, y) for k in (-z, z)],
        [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
        mat,
        bevel,
        parent,
    )
    o.location = loc
    return o


def screw(m, loc, parent=None, r=0.031):
    x, y, z = loc
    cyl("fastener", r, 0.009, loc, m.metal, 0.003, parent, v=32)
    slot = block("slot", (r * 1.5, r * 0.24, 0.002), (x, y, z + 0.0045), m.dark, parent=parent)
    slot.rotation_euler.z = 7 * x + 13 * y


def quad(name, w, h, mat, parent=None):
    """An upright picture plane, w by h, facing -y, with the texture the right way up."""
    o = mesh(
        name,
        [(-w / 2, 0, -h / 2), (w / 2, 0, -h / 2), (w / 2, 0, h / 2), (-w / 2, 0, h / 2)],
        [(0, 1, 2, 3)],
        mat,
        parent=parent,
    )
    uv = o.data.uv_layers.new()
    for i, c in enumerate([(0, 0), (1, 0), (1, 1), (0, 1)]):
        uv.data[i].uv = c
    return o


def tube(name, pts, r, mat, parent=None):
    cu = bpy.data.curves.new(name, "CURVE")
    cu.dimensions, cu.bevel_depth, cu.bevel_resolution, cu.resolution_u = "3D", r, 8, 24
    sp = cu.splines.new("BEZIER")
    sp.bezier_points.add(len(pts) - 1)
    for bp, p in zip(sp.bezier_points, pts, strict=True):
        bp.co, bp.handle_left_type, bp.handle_right_type = p, "AUTO", "AUTO"
    o = bpy.data.objects.new(name, cu)
    bpy.context.scene.collection.objects.link(o)
    cu.materials.append(mat)
    o.parent = parent
    return o


def empty(name, loc=(0, 0, 0), parent=None):
    o = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(o)
    o.location, o.parent = loc, parent
    return o


def display_panel(m, parent, width=4.55, cols=T.COLS):
    """Build the window facing local -Y and return its image texture node."""
    height = width * 46 / (cols * 8 + 12)
    block("bezel", (width + 0.10, 0.07, height + 0.07), (0, 0.015, 0), m.dark, 0.02, parent)
    DISPLAY, dimg = emissive("display", 2.85)
    quad("display", width, height, DISPLAY, parent).location = (0, -0.0215, 0)
    for side in (-1, 1):
        block(
            "window lip",
            (width + 0.018, 0.018, 0.012),
            (0, -0.023, side * (height / 2 + 0.008)),
            m.metal,
            0.005,
            parent,
        )
        block(
            "window seal", (0.021, 0.024, height + 0.024), (side * (width / 2 + 0.01), -0.022, 0), m.dark, 0.006, parent
        )
    return dimg


def room(m, speaker_x=3.48):
    mesh("table", [(-9, -7, 0), (9, -7, 0), (9, 3.4, 0), (-9, 3.4, 0)], [(0, 1, 2, 3)], m.wood)
    mesh("wall", [(-14, 4.6, -4), (14, 4.6, -4), (14, 4.6, 10), (-14, 4.6, 10)], [(0, 1, 2, 3)], m.wall)
    for i in range(-32, 33):
        block("acoustic slat", (0.18, 0.18, 9), (0.246 * i, 4.5, 3), m.wood, 0.012)
    for side in (-1, 1):
        x = side * speaker_x
        block("monitor", (1.52, 1.08, 2.32), (x, 2.76, 1.16), m.dark, 0.06)
        for radius, z in ((0.57, 0.87), (0.24, 1.84)):
            for j, (size, material) in enumerate(
                ((1, m.rubber), (0.92, m.metal), (0.90, m.dark), (0.72, m.rubber), (0.37, m.dark))
            ):
                cyl(
                    "driver",
                    radius * size,
                    0.05,
                    (x, 2.21 - j * 0.016, z),
                    material,
                    0.018,
                    v=96,
                    rot=(math.pi / 2, 0, 0),
                )


def deck(m, tex):
    # The deck: a wedge whose front slopes back to hold the display.
    W, F0, F1, BK = 2.52, -2.35, -1.80, 1.85
    mesh(
        "deck",
        [(x, y, z) for x in (-W, W) for y, z in ((F0, 0.06), (F0, 0.16), (F1, TOP), (BK, TOP), (BK, 0.06))],
        [(4, 3, 2, 1, 0), (5, 6, 7, 8, 9), (0, 1, 6, 5), (1, 2, 7, 6), (2, 3, 8, 7), (3, 4, 9, 8), (4, 0, 5, 9)],
        m.body,
        0.07,
    )
    for x in (-2.1, 2.1):
        for y in (-1.9, 1.5):
            cyl("foot", 0.2, 0.08, (x, y, 0.04), m.rubber, 0.01, v=48)

    slope = Vector((0, F1 - F0, TOP - 0.16))
    tilt = math.atan2(slope.y, slope.z)
    face = empty("face", (0, (F0 + F1) / 2, (0.16 + TOP) / 2))
    for side in (-1, 1):
        block("walnut cheek", (0.115, 3.62, 0.70), (side * W, 0.015, 0.43), m.wood, 0.036)
        for y in (-1.62, 1.67):
            screw(m, (side * 2.36, y, TOP))
    block("isolation layer", (4.96, 4.12, 0.10), (0, -0.25, 0.10), m.rubber, 0.04)

    face.rotation_euler = (-tilt, 0, 0)
    dimg = display_panel(m, face)

    # Platter, slipmat, spindle.
    spin = empty("spin", (C.x, C.y, 0))
    cyl("well", 1.66, 0.02, (C.x, C.y, TOP + 0.002), m.dark, 0.005)
    cyl("platter", 1.60, 0.12, (0, 0, TOP + 0.07), m.metal, 0.02, spin)
    cyl("platter band", 1.602, 0.061, (0, 0, TOP + 0.075), m.dark, 0.003, spin)
    for i in range(120):  # strobe dots on the platter's rim
        t = i * math.tau / 120
        cyl(
            "dot",
            0.013,
            0.012,
            (1.604 * math.cos(t), 1.604 * math.sin(t), TOP + 0.075),
            m.metal,
            0,
            spin,
            v=10,
            rot=(0, math.pi / 2, t),
        )
    cyl("mat", 1.54, 0.028, (0, 0, PLAT - 0.016), m.rubber, 0.006, spin)
    for i in range(1, 11):
        radius = 1.54 - i * 0.135
        verts = [
            (r * math.cos(j * math.tau / 192), r * math.sin(j * math.tau / 192), PLAT)
            for j in range(192)
            for r in (radius, radius + 0.036)
        ]
        faces = [(j, j + 1, (j + 3) % len(verts), (j + 2) % len(verts)) for j in range(0, len(verts), 2)]
        mesh("mat rib", verts, faces, m.dark, parent=spin)
    cyl("spindle", 0.035, 0.22, (0, 0, PLAT + 0.06), m.metal, 0.015, spin, v=32)

    # Records. The last carries the app's mark.
    records = {}
    for k in (FIRST, *IN):
        e = empty(f"rec-{k}")
        art = tex / f"disc-{k}.png"
        cyl(f"disc-{k}", R, 0.028, (0, 0, 0.014), vinyl(k, art), 0.006, e, v=384)
        cyl(f"hole-{k}", 0.05, 0.0302, (0, 0, 0.0142), m.dark, 0.001, e, v=48)
        e.rotation_mode = "ZXY"  # spin in its own plane first, then tilt
        records[k] = e

    # Tonearm: pivot, counterweight, S-shaped tube, headshell and needle. It points along +x before turning.
    cyl("arm-base", 0.36, 0.10, (P.x, P.y, TOP + 0.05), m.metal, 0.02)
    cyl("arm-post", 0.17, 0.30, (P.x, P.y, TOP + 0.20), m.dark, 0.02)
    cyl("bearing rim", 0.31, 0.033, (P.x, P.y, TOP + 0.105), m.dark, 0.008)
    cyl("bearing race", 0.24, 0.045, (P.x, P.y, TOP + 0.134), m.brass, 0.008)
    for i in range(3):
        angle = math.tau * i / 3
        screw(m, (P.x + 0.275 * math.cos(angle), P.y + 0.275 * math.sin(angle), TOP + 0.122))
    yaw = empty("yaw", (P.x, P.y, TOP + 0.36))
    pitch = empty("pitch", parent=yaw)
    cyl("gimbal", 0.13, 0.20, (0, 0, 0), m.metal, 0.02, yaw, v=64)
    cyl("gimbal cap", 0.095, 0.018, (0, 0, 0.10), m.dark, 0.005, yaw)
    screw(m, (0, 0, 0.11), yaw, 0.045)
    for side in (-1, 1):
        cyl("trunnion", 0.07, 0.068, (0, side * 0.13, 0), m.brass, 0.009, yaw, rot=(math.pi / 2, 0, 0))
    tube(
        "arm",
        [(-0.45, 0, 0), (0, 0, 0), (0.75, 0.10, 0), (1.45, -0.06, -0.02), (1.98, -0.02, -0.07)],
        0.032,
        m.metal,
        pitch,
    )
    cyl("weight", 0.15, 0.30, (-0.42, 0, 0), m.dark, 0.03, pitch, v=64, rot=(0, math.pi / 2, 0))
    for x in (-0.52, -0.34, -0.30):
        cyl("balance ring", 0.151, 0.014, (x, 0, 0), m.metal, 0.003, pitch, v=64, rot=(0, math.pi / 2, 0))
    mesh(
        "headshell",
        [(x, y, z) for x, w in ((1.93, 0.045), (2.36, 0.085)) for y in (-w, w) for z in (-0.105, -0.055)],
        [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
        m.dark,
        0.012,
        pitch,
    )
    mesh(
        "cartridge",
        [(x, y, z) for x in (2.10, 2.34) for y in (-0.055, 0.055) for z in (-0.185, -0.10)],
        [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
        m.brass,
        0.01,
        pitch,
    )
    tube("lift", [(2.33, 0.08, -0.08), (2.40, 0.14, -0.06), (2.44, 0.22, -0.02)], 0.010, m.metal, pitch)

    for side in (-1, 1):
        screw(m, (2.23, side * 0.046, -0.054), pitch, 0.021)
        block("insulator", (0.175, 0.009, 0.035), (2.205, side * 0.055, -0.138), m.dark, 0.004, pitch)
    block("stylus grip", (0.175, 0.117, 0.038), (2.267, 0, -0.184), m.dark, 0.007, pitch)
    block("insert", (0.012, 0.093, 0.013), (2.353, 0, -0.184), m.brass, 0.003, pitch)
    tube("cantilever", [(2.213, 0, -0.196), (2.261, 0, -0.218), (ARM, 0, -0.229)], 0.006, m.metal, pitch)
    cyl("diamond", 0.001, 0.017, (ARM, 0, -0.237), m.metal, 0, pitch, r2=0.006, v=12)

    # Volume and speed controls, front right.
    for i, (x, y, r) in enumerate(((1.62, -1.20, 0.24), (2.14, -1.20, 0.13))):
        cyl("recess", r + 0.031, 0.016, (x, y, TOP + 0.006), m.rubber, 0.006, v=96)
        cyl("collar", r + 0.012, 0.04, (x, y, TOP + 0.03), m.metal, 0.005, v=96)
        knob = m.dark if i == 0 else m.brass
        cyl(f"knob{i}", r, 0.15, (x, y, TOP + 0.108), knob, 0.015, v=96)
        cyl("dial cap", r - 0.021, 0.008, (x, y, TOP + 0.183), knob, 0.003, v=96)
        # Cut flutes round the grip with one continuous corrugated band.
        count = 192 if not i else 112
        verts = []
        for j in range(count):
            radius, angle = r + (0.005 if j % 2 else -0.001), math.tau * j / count
            verts.extend((x + radius * math.cos(angle), y + radius * math.sin(angle), TOP + z) for z in (0.051, 0.16))
        faces = [(j, (j + 2) % len(verts), (j + 3) % len(verts), j + 1) for j in range(0, len(verts), 2)]
        mesh("knurl", verts, faces, knob)
        for j in range(21):
            angle = math.radians(-45 + 13.5 * j)
            dx, dy = math.cos(angle), math.sin(angle)
            length = 0.061 if j % 5 == 0 else 0.028
            rr = r + 0.05 + length / 2
            mark = block("index", (length, 0.011, 0.002), (x + rr * dx, y + rr * dy, TOP + 0.001), m.dark)
            mark.rotation_euler.z = angle
        angle = (2.0, 0.6)[i]
        mark = block(
            "pointer",
            (r * 0.46, 0.016, 0.003),
            (x + 0.64 * r * math.cos(angle), y + 0.64 * r * math.sin(angle), TOP + 0.188),
            m.brass if not i else m.dark,
        )
        mark.rotation_euler.z = angle
    return dimg, spin, records, yaw, pitch


# ---------------------------------------------------------------- motion


def ease(x, a=0.0, b=1.0):
    x = min(1, max(0, (x - a) / (b - a)))
    return x * x * x * (x * (6 * x - 15) + 10)


def out(x, a=0.0, b=1.0):
    return 1 - (1 - min(1, max(0, (x - a) / (b - a)))) ** 3


def arm_yaw(r):
    """Turn of the arm that puts the needle at radius r on the record."""
    d = Vector((C.x - P.x, C.y - P.y))
    dist = d.length
    return math.atan2(d.y, d.x) + math.acos((ARM**2 + dist**2 - r**2) / (2 * ARM * dist))


REST = math.radians(-97)
DOWN = math.asin((TOP + 0.36 - PLAT - 0.028) / math.hypot(ARM, 0.245)) - math.atan2(0.245, ARM)
UP = math.radians(-7)


def playing(k, t):
    # The arm starts partway through each side, not at the lead-in.
    length, pos = T.TRACKS[k][3:5]
    elapsed = t - IN[k]["needle"] if k in IN else t
    radius = 1.41 - (0.91 * (pos + elapsed) / length if length else 0)
    return arm_yaw(radius), DOWN


def arm(t):
    for ch in T.CHANGES:
        if t < ch["lift"]:
            return playing(ch["old"], t)
        n = ch["needle"]
        if n is not None and t >= n:
            continue
        start = ch["lift"]
        swing = out(t, start + 0.02, ch["eject"] + 0.035)
        lift = out(t, start, ch["eject"])
        y = playing(ch["old"], start)[0]
        y += (REST - y) * swing
        p = DOWN + (UP - DOWN) * lift
        if n is not None:
            # Keep the arm clear until the falling disc reaches the mat.
            y += (playing(ch["new"], n)[0] - REST) * ease(t, ch["land"], n - 0.08)
            p += (DOWN - UP) * ease(t, n - 0.12, n)
        return y, p


TURN = math.tau * (100 / 3) / 60  # 33⅓ rpm


def platter(t):
    """Coast to a halt on the final skip, then spin the logo record up to speed."""
    cut, back = LAST["lift"], LAST["land"]
    if t < cut:
        return -TURN * t
    elapsed = max(0, t - back)
    ramp = min(1, elapsed / 0.8)
    return -TURN * (cut + 0.2 * out(t, cut, cut + 0.6) + elapsed - 0.4 * ramp * (2 - ramp))


HIDE = Vector((0, 40, 0))


def record(k, t):
    """Position and turn of a record: dropped from above, played, then thrown out."""
    seat = Vector((C.x, C.y, PLAT))
    inn, outt = IN.get(k), OUT.get(k)
    angle = platter(t)
    if k == LOGO:
        angle -= platter(T.END - 1)  # mark upright on the closing hold
    rot = Euler((0, 0, angle))
    if inn and t < inn["land"]:
        drop = 0.28
        if t < inn["land"] - drop:
            return HIDE, rot
        # Tip away from the strip light on approach. Carry speed into the
        # shot so the visible descent spans several frames, not one white glint.
        remaining = (inn["land"] - t) / drop
        return seat + Vector((0, 0, 3.35 * remaining)), Euler(
            (math.radians(18) * remaining, math.radians(48) * remaining, angle - 3 * remaining)
        )
    if inn and t < inn["land"] + 0.3:
        s = (t - inn["land"]) / 0.3
        return seat + Vector((0, 0, 0.10 * abs(math.sin(s * math.tau)) * (1 - s) ** 2)), rot
    if outt and t >= outt["eject"]:
        s = t - outt["eject"]
        if outt["throw"] == "camera":
            # Both throws cross the lens plane on its right, never covering
            # the entire sensor. Keep moving until safely past the camera.
            duration = 0.60 if outt is LAST else 0.40
            u = s / duration
            if u > 1.12:
                return HIDE, rot
            pos = seat + Vector((3.10 * u * u, -8.1 * u, 4.0 * u + 5.1 * u * (1 - u)))
            return pos, Euler((1.0 * out(u, 0, 0.88), -0.37 * u, angle - 17 * s))
        if s > 0.68:
            return HIDE, rot
        hop = Vector((-22 * s * s, 0.42 * s, 0.55 * out(s, 0, 0.22) + 1.7 * s))
        return seat + hop, Euler((-0.19 * min(1, 3 * s), -0.51 * min(1, 3 * s), angle - 9 * s))
    return seat, rot


# Room light takes the colour of the record that's on.
def sleeve_colors(tex):
    """Use the app's hue, with a little white in the light for the metalwork."""
    colors = {LOGO: Vector(srgb("#ffaf53")[:3])}
    for track in T.TRACKS:
        svg = (tex / f"disc-{track}.svg").read_text()
        hue = float(re.search(r"hsl\(([\d.]+),", svg)[1])
        rgb = colorsys.hsv_to_rgb(hue / 360, 0.76, 1)
        colors[track] = Vector(tuple(value**2.2 for value in rgb))
    return colors


KEY = {"a": 1.0, "b": 1.15, "c": 0.95, "d": 1.05, "e": 1.2, "f": 1.0, "g": 0.92}


def mood(t, colors):
    col, k = colors[FIRST], KEY[FIRST]
    for ch in T.CHANGES:
        new = ch["new"]
        at = ch["needle"] or ch["land"]
        x = ease(t, ch["land"] - 0.08, at + 0.13)
        col, k = col.lerp(colors[new], x), k + (KEY[new] - k) * x
    if T.LOCK_AT <= t < LOCK_OFF:
        k *= 0.78 + 1.0 * math.exp(-7 * T.beat(t)[1])
    dim = ease(t, LAST["eject"], LAST["eject"] + 0.65) - ease(t, LAST["land"] - 0.5, LAST["land"] + 0.25)
    return col, k * (1 - 0.74 * dim)


def look(cam, tgt, roll=0.0):
    q = (Vector(tgt) - Vector(cam)).to_track_quat("-Z", "Y").to_matrix().to_4x4()
    return Matrix.Translation(cam) @ q @ Matrix.Rotation(roll, 4, "Z")


def mix(u, v, x):
    return tuple(p + (q - p) * x for p, q in zip(u, v, strict=True))


def tablet(m, tex):
    """The physical page and pointer, including both close-up camera moves."""
    # The tablet behind the deck, showing the now-playing page.
    TW, TH = 3.36, 2.10
    tab = empty("tablet", (-0.35, 2.42, 1.34))
    tab.rotation_euler = (math.radians(-9), 0, 0)
    mesh(
        "tab-body",
        [
            (x, y, z)
            for x in (-TW / 2 - 0.09, TW / 2 + 0.09)
            for y in (0, 0.09)
            for z in (-TH / 2 - 0.09, TH / 2 + 0.09)
        ],
        [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
        m.dark,
        0.04,
        tab,
    )
    SCREEN, simg = emissive("screen", 1.25, gloss=False)
    quad("screen", TW, TH, SCREEN, tab).location = (0, -0.002, 0)
    ARROW, _ = principled("arrow", "#ffffff", 0.5)
    an = next(n for n in ARROW.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    an.inputs["Emission Color"].default_value, an.inputs["Emission Strength"].default_value = (1, 1, 1, 1), 1.0
    EDGE, _ = principled("edge", "#000000", 0.6)
    shape = [(0, 0), (0, -17), (3.9, -13.3), (6.6, -19.6), (9.2, -18.5), (6.6, -12.3), (12, -12.3)]
    px = TW / 1440 * 1.7
    ptr = empty("pointer", parent=tab)
    mesh("ptr", [(x * px, -0.012, y * px) for x, y in shape], [(0, 1, 2, 5, 6), (2, 3, 4, 5)], ARROW, parent=ptr)
    grown = [((x - 4) * 1.22 + 4, (y + 9) * 1.14 - 9) for x, y in shape]
    mesh("ptr-edge", [(x * px, -0.010, y * px) for x, y in grown], [(0, 1, 2, 5, 6), (2, 3, 4, 5)], EDGE, parent=ptr)
    colors = sleeve_colors(tex)
    spots = json.loads((tex / "spots.json").read_text())
    on = [(FIRST, 0)] + [(c["new"], c["land"]) for c in T.CHANGES]

    def pose(t):
        """Where the tablet stands: behind the deck, or raised clear of it while the page fills the shot."""
        return (-0.35, 2.42, 2.75 if shot_at(t) in ("page", "click") else 1.34)

    def page_camera(t):
        """Straight on to the page, framing a width and a centre in pixels of the 1440 x 900 page."""
        lens = 52
        whole, card = (1880, 720, 450), (1080, 464, 350)
        if shot_at(t) == "page":
            x = ease(t, T.LOCK_AT + 180 / T.LOCK_BPM, T.LOCK_AT + 265 / T.LOCK_BPM)
            drift = (t - SHOTS["page"]) / (SHOTS["needle"] - SHOTS["page"])
            width = whole[0] * (card[0] / whole[0]) ** x
            near = (whole[0] - width) / (whole[0] - card[0])
            width *= 1 - 0.03 * drift
            px, py, yaw = (
                whole[1] + (card[1] - whole[1]) * near,
                whole[2] + (card[2] - whole[2]) * near,
                math.radians(7) * (1 - near),
            )
        else:
            width, px, py, yaw = card[0] - 28 * (t - SHOTS["click"]), card[1], card[2], 0
        frame = Matrix.Translation(pose(t)) @ tab.rotation_euler.to_matrix().to_4x4()
        tgt = frame @ Vector(((px / 1440 - 0.5) * TW, 0, (0.5 - py / 900) * TH))
        away = width / 1440 * TW * lens / 36
        c = tgt + frame.to_3x3() @ Vector((math.sin(yaw), -math.cos(yaw), 0)) * away
        return look(c, tgt), lens, tgt, 5.6

    def cursor_at(t):
        """Pointer position on the page, in page pixels."""
        b = spots["f-skip"]
        end = (b["x"] + b["width"] * 0.55, b["y"] + b["height"] * 0.5)
        x = ease(t, SHOTS["click"], HOVER)
        return end[0] + 170 * (1 - x), end[1] - 95 * (1 - x)

    def place(t):
        tab.location = pose(t)
        cx, cy = cursor_at(t)
        showing = SHOTS["click"] <= t < SHOTS["fling"]
        ptr.location = ((cx / 1440 - 0.5) * TW, 0, (0.5 - cy / 900) * TH) if showing else (0, 1, 0)
        press = 1 - 0.18 * (1 - ease(abs(t - T.CLICK), 0, 0.1))
        ptr.scale = (press, 1, press)

    def update(t):
        song = next(k for k, s in reversed(on) if s <= t)
        simg.image = image(tex / ("page-hover.png" if HOVER <= t < SHOTS["fling"] else f"page-{song}.png"))

    return SimpleNamespace(
        obj=tab, ptr=ptr, place=place, update=update, page_camera=page_camera, mood=lambda t: mood(t, colors)
    )


def shot_at(t):
    return next(name for name, start in reversed(T.SHOTS) if start <= t)


def camera(t, tab):
    """Matrix, focal length, focus point, f-stop."""
    shot = shot_at(t)
    since = t - SHOTS[shot]
    if shot in ("deck", "deck3", "fling"):
        near, far = ((0, -7.78, 4.82), (0, -0.58, 0.50)), ((0, -8.20, 5.10), (0, -0.55, 0.54))
        x = {
            "deck": ease(t, 0, T.LOCK_AT),
            "deck3": 0.25,
            "fling": 1 - ease(t, SHOTS["fling"], LAST["land"] + 0.8),
        }[shot]
        c, g = mix(near[0], far[0], x), mix(near[1], far[1], x)
        for ch in T.CHANGES:
            s = t - ch["land"]
            if 0 <= s < 0.5:
                c = (c[0], c[1], c[2] - 0.064 * math.exp(-9 * s) * math.sin(38 * s))
        roll = 0.0
        if T.LOCK_AT <= t < LOCK_OFF:
            i, ago = T.beat(t)
            hit = math.exp(-11 * ago)
            c = (c[0] + 0.033 * hit * (-1) ** i, c[1] + 0.14 * hit, c[2])
            roll = math.radians(0.75) * hit * (-1) ** i
        return look(c, g, roll), 46, (0.0, -1.26, 0.68), 2.0
    if shot == "needle":
        y, p = arm(t)
        tip = Vector((P.x, P.y, TOP + 0.36)) + Euler((0, p, y)).to_matrix() @ Vector((ARM, 0, -0.245))
        c = tip + Vector((-1.06 + 0.23 * since, -1.43, 0.36))
        c.z += 0.026 * math.exp(-11 * T.beat(t)[1])
        return look(c, tip + Vector((0.076, 0.04, 0.092))), 65, tip, 3.4
    return tab.page_camera(t)


# ---------------------------------------------------------------- light, camera, render


def area(name, loc, tgt, size, power, color="#ffffff"):
    lamp = bpy.data.lights.new(name, "AREA")
    lamp.shape, lamp.size, lamp.size_y, lamp.energy, lamp.color = "RECTANGLE", *size, power, srgb(color)[:3]
    o = bpy.data.objects.new(name, lamp)
    bpy.context.scene.collection.objects.link(o)
    o.matrix_world = look(loc, tgt)
    return lamp


def lighting(scene):
    soft = area("soft", (-4.2, -2.8, 5.6), (-0.3, 0, 0.8), (3.6, 2.6), 335, "#ffeede")
    rim = area("rim", (4.2, 2.2, 3.6), (0, 0.2, 0.9), (1.5, 3.0), 430)
    back = area("back", (-3.8, 3.35, 1.9), (1.5, 4.6, 2.2), (0.8, 3.0), 315)
    strip = area("strip", (-2.0, 3.12, 2.95), (-0.4, 0.2, 0.9), (1.56, 0.55), 39, "#e0ecff")
    edge = area("edge", (-4.0, 0.34, 2.0), (0, 0, 1), (0.45, 2.6), 68, "#ffddb0")
    fill = area("fill", (0.5, -8.6, 2.2), (0.3, -1.5, 2.4), (2.0, 1.2), 0, "#ffd9b0")
    world = bpy.data.worlds.new("world")
    scene.world, world.use_nodes = world, True
    next(n for n in world.node_tree.nodes if n.type == "BACKGROUND").inputs[0].default_value = (0.012, 0.010, 0.009, 1)
    return SimpleNamespace(soft=soft, rim=rim, back=back, strip=strip, edge=edge, fill=fill)


def set_lights(lights, color, intensity, fill=0):
    lights.rim.color, lights.rim.energy = color, 430 * intensity
    lights.back.color, lights.back.energy = color, 315 * intensity
    lights.fill.energy = fill


def camera_object(scene):
    cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam"))
    scene.collection.objects.link(cam)
    scene.camera = cam
    cam.data.dof.use_dof = True
    return cam


def turntable(scene, tex):
    m = materials()
    dimg, spin, records, yaw, pitch = deck(m, tex)
    tab = tablet(m, tex)
    room(m)
    lights = lighting(scene)
    cam = camera_object(scene)
    order = json.loads((tex / "display.json").read_text())
    bpy.context.view_layer.update()
    moving = [yaw, pitch, spin, cam, tab.obj, tab.ptr, *records.values()]
    cuts = {round(s * T.FPS) for _, s in T.SHOTS}

    def place(t):
        y, p = arm(t)
        yaw.rotation_euler, pitch.rotation_euler = (0, 0, y), (0, p, 0)
        spin.rotation_euler = (0, 0, platter(t))
        for k, o in records.items():
            o.location, o.rotation_euler = record(k, t)
        fill = sum(
            310 * out(t, ch["eject"], ch["eject"] + 0.12) * (1 - ease(t, ch["eject"] + 0.30, ch["eject"] + 0.54))
            for ch in T.CHANGES
            if ch["throw"] == "camera"
        )
        set_lights(lights, *tab.mood(t), fill)
        m, lens, focus, stop = camera(t, tab)
        cam.matrix_world = m
        cam.data.lens, cam.data.dof.aperture_fstop = lens, stop
        cam.data.dof.focus_distance = max(0.2, -(m.inverted() @ Vector(focus)).z)
        tab.place(t)

    def keys(f):
        """Set the pose at a frame and its neighbours, so motion blur knows where everything is going."""
        for o in moving:
            o.animation_data_clear()
        for g in (f - 1, f, f + 1):
            src = f if o_cut(f, g, cuts) else g
            place(src / T.FPS)
            for k, o in records.items():  # one that appears or vanishes must not blur across the room
                here = record(k, f / T.FPS)
                if (o.location == HIDE) != (here[0] == HIDE):
                    o.location, o.rotation_euler = here
            for o in moving:
                if o is not cam:
                    o.keyframe_insert("location", frame=g)
                    o.keyframe_insert("rotation_euler", frame=g)
                else:
                    o.rotation_mode = "QUATERNION"
                    o.keyframe_insert("location", frame=g)
                    o.keyframe_insert("rotation_quaternion", frame=g)
        for o in moving:
            for fc in curves(o):
                for kp in fc.keyframe_points:
                    kp.interpolation = "LINEAR"
        place(f / T.FPS)
        dimg.image = image(tex / "display" / order[f])
        tab.update(f / T.FPS)

    return keys


def o_cut(f, g, cuts):
    return (g < f and f in cuts) or (g > f and g in cuts)


def curves(o):
    act = o.animation_data.action
    if hasattr(act, "fcurves"):
        return list(act.fcurves)
    return [fc for layer in act.layers for st in layer.strips for bag in st.channelbags for fc in bag.fcurves]


def render_settings(scene, samples=SAMPLES, scale=100, gpu=False):
    r = scene.render
    r.engine = "CYCLES"
    r.resolution_x, r.resolution_y, r.resolution_percentage = 1920, 1080, scale
    r.use_motion_blur, r.motion_blur_shutter = True, 0.75
    r.use_persistent_data = True
    r.image_settings.file_format = "PNG"
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.look = "AgX - Medium High Contrast"
    scene.cycles.samples = samples
    # Integrate bright edges spatially and over the shutter, never across
    # output frames. Keep stochastic sampling correlated between frames.
    scene.cycles.filter_width = 2.2
    scene.cycles.use_animated_seed = False
    scene.cycles.light_sampling_threshold = 0.0
    scene.cycles.use_adaptive_sampling, scene.cycles.adaptive_threshold = True, 0.035
    scene.cycles.adaptive_min_samples = min(16, samples)
    scene.cycles.use_denoising, scene.cycles.denoiser = True, "OPENIMAGEDENOISE"
    # Don't guide the denoiser with the high-frequency groove normals.
    scene.cycles.denoising_input_passes = "RGB_ALBEDO"
    scene.cycles.denoising_prefilter = "ACCURATE"
    scene.cycles.max_bounces, scene.cycles.glossy_bounces, scene.cycles.diffuse_bounces = 3, 2, 1
    scene.cycles.sample_clamp_direct, scene.cycles.sample_clamp_indirect = 4.0, 0.8
    scene.cycles.caustics_reflective = scene.cycles.caustics_refractive = False
    if gpu:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = "CUDA"
        prefs.get_devices()
        for d in prefs.devices:
            d.use = d.type == "CUDA"
        scene.cycles.device = "GPU"


def render_frames(scene, args, setup):
    args.out.mkdir(parents=True, exist_ok=True)
    if args.frames:
        todo = [int(x) for x in args.frames.split(",")]
    else:
        lo, hi, *step = map(int, (args.range or f"0:{scene.frame_end + 1}").split(":"))
        todo = range(lo, hi, *step)
    for f in todo:
        dst = args.out / f"{f:04d}.png"
        if dst.exists() and not args.frames:
            continue
        setup(f)
        scene.frame_set(f)
        scene.render.filepath = str(dst)
        bpy.ops.render.render(write_still=True)
        print("done", f, flush=True)


if __name__ == "__main__":
    args = parse_args()
    scene = reset_scene(T.FPS, T.FRAMES)
    render_settings(scene, args.samples, args.scale, args.gpu)
    render_frames(scene, args, turntable(scene, args.textures.resolve()))
