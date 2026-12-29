"""The turntable film, built and rendered in headless Blender.

blender -b --python launch/film/scene.py -- TEXTURES OUT [--frames 0,40,200 | --range 0:780] [--samples 48] [--scale 100] [--gpu]
"""

import argparse
import json
import math
import sys
from pathlib import Path

import bpy
from mathutils import Euler, Matrix, Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timeline as T

ap = argparse.ArgumentParser()
ap.add_argument("textures", type=Path)
ap.add_argument("out", type=Path)
ap.add_argument("--frames")
ap.add_argument("--range")
ap.add_argument("--samples", type=int, default=48)
ap.add_argument("--scale", type=int, default=100)
ap.add_argument("--gpu", action="store_true")
a = ap.parse_args(sys.argv[sys.argv.index("--") + 1 :])
TEX = a.textures.resolve()

bpy.ops.wm.read_factory_settings(use_empty=True)
S = bpy.context.scene
S.render.fps, S.frame_start, S.frame_end = T.FPS, 0, T.FRAMES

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


BODY, _ = principled("body", "#cfc4b0", 0.42, bump=0.12, scale=260)
DARK, _ = principled("dark", "#1b1917", 0.5, bump=0.1, scale=300)
METAL, _ = principled("metal", "#c9c6c0", 0.22, metal=1.0)
BRASS, _ = principled("brass", "#d79a3c", 0.25, metal=1.0)
RUBBER, _ = principled("rubber", "#0c0c0c", 0.75)
WALL, _ = principled("wall", "#6a6259", 0.9, bump=0.35, scale=22)
TABLE, _ = principled("table", "#2e241d", 0.75, bump=0.35, scale=90)
ROOT = {}


def image(p: Path):
    return bpy.data.images.load(str(p), check_existing=True)


def vinyl(name: str, tex: Path | None):
    """A picture disc: the app's sleeve art under glossy, grooved vinyl."""
    m, n = principled(f"vinyl-{name}", "#14110d", 0.3, coat=0.7)
    t = m.node_tree
    N = t.nodes.new
    tc, sep, ln = N("ShaderNodeTexCoord"), N("ShaderNodeSeparateXYZ"), N("ShaderNodeVectorMath")
    flat = N("ShaderNodeCombineXYZ")
    ln.operation = "LENGTH"
    t.links.new(tc.outputs["Object"], sep.inputs[0])
    t.links.new(sep.outputs["X"], flat.inputs["X"])
    t.links.new(sep.outputs["Y"], flat.inputs["Y"])
    t.links.new(flat.outputs[0], ln.inputs[0])
    if tex:
        img, uv = N("ShaderNodeTexImage"), N("ShaderNodeMapping")
        img.image, img.extension = image(tex), "EXTEND"
        uv.inputs["Location"].default_value = (0.5, 0.5, 0)
        uv.inputs["Scale"].default_value = (0.5 / R, 0.5 / R, 1)
        t.links.new(flat.outputs[0], uv.inputs["Vector"])
        t.links.new(uv.outputs[0], img.inputs["Vector"])
        t.links.new(img.outputs["Color"], n.inputs["Base Color"])
        t.links.new(img.outputs["Color"], n.inputs["Emission Color"])
        n.inputs["Emission Strength"].default_value = 0.12
    # Grooves outside the label, with the wider gaps between songs that a real side has.
    mul, sine, mask, gap = N("ShaderNodeMath"), N("ShaderNodeMath"), N("ShaderNodeMapRange"), N("ShaderNodeMath")
    mul.operation, sine.operation, gap.operation = "MULTIPLY", "SINE", "MULTIPLY"
    mul.inputs[1].default_value = 1000
    t.links.new(ln.outputs["Value"], mul.inputs[0])
    t.links.new(mul.outputs[0], sine.inputs[0])
    mask.inputs["From Min"].default_value, mask.inputs["From Max"].default_value = 0.47, 0.50
    t.links.new(ln.outputs["Value"], mask.inputs["Value"])
    t.links.new(sine.outputs[0], gap.inputs[0])
    t.links.new(mask.outputs[0], gap.inputs[1])
    b = N("ShaderNodeBump")
    b.inputs["Strength"].default_value, b.inputs["Distance"].default_value = 0.35, 0.004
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
    S.collection.objects.link(o)
    o.parent = parent
    return finish(o, mat, bevel)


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
    S.collection.objects.link(o)
    cu.materials.append(mat)
    o.parent = parent
    return o


def empty(name, loc=(0, 0, 0), parent=None):
    o = bpy.data.objects.new(name, None)
    S.collection.objects.link(o)
    o.location, o.parent = loc, parent
    return o


# The deck: a wedge whose front slopes back to hold the display.
W, F0, F1, BK = 2.52, -2.35, -1.80, 1.85
deck = mesh(
    "deck",
    [(x, y, z) for x in (-W, W) for y, z in ((F0, 0.06), (F0, 0.16), (F1, TOP), (BK, TOP), (BK, 0.06))],
    [(4, 3, 2, 1, 0), (5, 6, 7, 8, 9), (0, 1, 6, 5), (1, 2, 7, 6), (2, 3, 8, 7), (3, 4, 9, 8), (4, 0, 5, 9)],
    BODY,
    0.07,
)
for x in (-2.1, 2.1):
    for y in (-1.9, 1.5):
        cyl("foot", 0.2, 0.08, (x, y, 0.04), RUBBER, 0.01, v=48)

slope = Vector((0, F1 - F0, TOP - 0.16))
tilt = math.atan2(slope.y, slope.z)
face = empty("face", (0, (F0 + F1) / 2, (0.16 + TOP) / 2))
face.rotation_euler = (-tilt, 0, 0)
DW = 4.55
DH = DW * 46 / 284
bez = mesh(
    "bezel",
    [
        (x, y, z)
        for x in (-DW / 2 - 0.05, DW / 2 + 0.05)
        for y in (-0.02, 0.05)
        for z in (-DH / 2 - 0.035, DH / 2 + 0.035)
    ],
    [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
    DARK,
    0.02,
    face,
)
DISPLAY, dimg = emissive("display", 2.6)
quad("display", DW, DH, DISPLAY, face).location = (0, -0.0215, 0)

# Platter, slipmat, spindle.
spin = empty("spin", (C.x, C.y, 0))
cyl("well", 1.66, 0.02, (C.x, C.y, TOP + 0.002), DARK, 0.005)
cyl("platter", 1.60, 0.12, (0, 0, TOP + 0.07), METAL, 0.02, spin)
for i in range(120):  # strobe dots on the platter's rim
    t = i * math.tau / 120
    cyl(
        "dot",
        0.013,
        0.012,
        (1.602 * math.cos(t), 1.602 * math.sin(t), TOP + 0.075),
        DARK,
        0,
        spin,
        v=10,
        rot=(0, math.pi / 2, t),
    )
cyl("mat", 1.54, 0.03, (0, 0, PLAT - 0.015), RUBBER, 0.006, spin)
cyl("spindle", 0.035, 0.22, (0, 0, PLAT + 0.06), METAL, 0.015, spin, v=32)

# Records. The last carries the app's mark.
records = {}
for k in "abcde":
    e = empty(f"rec-{k}")
    tex = TEX / f"disc-{k}.png"
    o = cyl(f"disc-{k}", R, 0.028, (0, 0, 0.014), vinyl(k, tex if tex.exists() else None), 0.006, e, v=256)
    cyl(f"hole-{k}", 0.05, 0.0302, (0, 0, 0.0142), DARK, 0, e, v=32)
    e.rotation_mode = "ZXY"  # spin in its own plane first, then tilt
    records[k] = e

# Tonearm: pivot, counterweight, S-shaped tube, headshell and needle. It points along +x before turning.
cyl("arm-base", 0.36, 0.10, (P.x, P.y, TOP + 0.05), METAL, 0.02)
cyl("arm-post", 0.17, 0.30, (P.x, P.y, TOP + 0.20), DARK, 0.02)
yaw = empty("yaw", (P.x, P.y, TOP + 0.36))
pitch = empty("pitch", parent=yaw)
cyl("gimbal", 0.13, 0.20, (0, 0, 0), METAL, 0.02, yaw, v=64)
tube(
    "arm", [(-0.45, 0, 0), (0, 0, 0), (0.75, 0.10, 0), (1.45, -0.06, -0.02), (1.98, -0.02, -0.07)], 0.032, METAL, pitch
)
cyl("weight", 0.15, 0.30, (-0.42, 0, 0), DARK, 0.03, pitch, v=64, rot=(0, math.pi / 2, 0))
head = mesh(
    "headshell",
    [(x, y, z) for x, w in ((1.93, 0.045), (2.36, 0.085)) for y in (-w, w) for z in (-0.105, -0.055)],
    [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
    DARK,
    0.012,
    pitch,
)
mesh(
    "cartridge",
    [(x, y, z) for x in (2.10, 2.34) for y in (-0.055, 0.055) for z in (-0.185, -0.10)],
    [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
    BRASS,
    0.01,
    pitch,
)
cyl("needle", 0.010, 0.075, (ARM, 0, -0.208), METAL, 0, pitch, r2=0.002, v=12, rot=(math.pi, 0, 0))
tube("lift", [(2.33, 0.08, -0.08), (2.40, 0.14, -0.06), (2.44, 0.22, -0.02)], 0.010, METAL, pitch)

# Volume and speed controls, front right.
for i, (x, y, r) in enumerate(((1.62, -1.20, 0.24), (2.14, -1.20, 0.13))):
    cyl(f"knob{i}", r, 0.16, (x, y, TOP + 0.08), DARK if i == 0 else BRASS, 0.025, v=96)
cyl("knob-mark", 0.018, 0.012, (1.52, -1.06, TOP + 0.163), BRASS, 0, v=24)

# The tablet behind the deck, showing the now-playing page.
TW, TH = 3.36, 2.10
tab = empty("tablet", (-0.35, 2.42, 1.34))
tab.rotation_euler = (math.radians(-9), 0, 0)
mesh(
    "tab-body",
    [(x, y, z) for x in (-TW / 2 - 0.09, TW / 2 + 0.09) for y in (0, 0.09) for z in (-TH / 2 - 0.09, TH / 2 + 0.09)],
    [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)],
    DARK,
    0.04,
    tab,
)
SCREEN, simg = emissive("screen", 1.25, gloss=False)
quad("screen", TW, TH, SCREEN, tab).location = (0, -0.002, 0)

mesh("table", [(-9, -7, 0), (9, -7, 0), (9, 3.4, 0), (-9, 3.4, 0)], [(0, 1, 2, 3)], TABLE)
mesh("wall", [(-14, 4.6, -4), (14, 4.6, -4), (14, 4.6, 10), (-14, 4.6, 10)], [(0, 1, 2, 3)], WALL)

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
DOWN = math.asin((0.36 + TOP - PLAT - 0.028 - 0.245) / ARM)  # needle on the vinyl
UP = math.radians(-7)
START = {
    "a": (0.86, -9),
    "b": (1.36, T.CHANGES[0]["needle"]),
    "c": (1.34, T.CHANGES[1]["needle"]),
    "d": (1.34, T.CHANGES[2]["needle"]),
}


def arm(t):
    for i, ch in enumerate(T.CHANGES):
        prev = T.CHANGES[i - 1]["needle"] if i else -9
        if t >= ch["lift"] and (i + 1 == len(T.CHANGES) or t < T.CHANGES[i + 1]["lift"]):
            r0 = START[ch["old"]][0] - 0.012 * min(ch["lift"] - prev, 9)
            fast = ch["old"] == "d"
            up = out(t, ch["lift"], ch["lift"] + (0.07 if fast else 0.16))
            swing = out(t, ch["lift"] + 0.03, ch["lift"] + (0.22 if fast else 0.42))
            y = arm_yaw(r0) + (REST - arm_yaw(r0)) * swing
            p = DOWN + (UP * (2.2 if fast else 1) - DOWN) * up
            if fast:  # it settles after being thrown back
                p += math.radians(5) * math.exp(-3 * (t - ch["lift"])) * math.sin(22 * (t - ch["lift"])) * up
                p += (UP - UP * 2.2) * ease(t, ch["lift"] + 0.3, ch["lift"] + 1.2)
            if ch["needle"]:
                n = ch["needle"]
                r1 = START[ch["new"]][0]
                y += (arm_yaw(r1) - REST) * ease(t, n - 0.62, n - 0.16)
                p += (DOWN - UP) * ease(t, n - 0.20, n)
                if t > n:
                    y = arm_yaw(r1 - 0.012 * (t - n))
                    k = 0.010 if ch["new"] == "d" else 0.0025
                    p = DOWN - k * (
                        math.exp(-10 * T.beat(t)[1]) if ch["new"] == "d" else 0.6 * abs(math.sin((t - n) * 5.6))
                    )
            return y, p
    return arm_yaw(START["a"][0] - 0.012 * (t + 9) * 0.4), DOWN - 0.004 * abs(math.sin(t * 31))


TURN = math.tau * (100 / 3) / 60  # 33⅓ rpm


def platter(t):
    """Turn of the platter: 33⅓ rpm, stopping dead when the last song is skipped, then starting again."""
    cut, back = T.CHANGES[3]["lift"], 23.0
    if t < cut:
        return -TURN * t
    stop = -TURN * (cut + 0.25 * out(t, cut, cut + 0.7))
    return stop - TURN * max(0, t - back) * ease(t, back, back + 1.0)


HIDE = Vector((0, 40, 0))


def record(k, t):
    """Position and turn of a record: dropped from above, played, then thrown out."""
    seat = Vector((C.x, C.y, PLAT))
    inn = next((c for c in T.CHANGES if c["new"] == k), None)
    outt = next((c for c in T.CHANGES if c["old"] == k), None)
    rot = Euler((0, 0, platter(t)))
    if inn and t < inn["land"]:
        drop = 0.42
        if t < inn["land"] - drop:
            return HIDE, rot
        x = (t - inn["land"] + drop) / drop
        return seat + Vector((0, 0, 3.6 * (1 - x * x))), Euler(
            (math.radians(9) * (1 - x), math.radians(-14) * (1 - x), platter(t) - 3 * (1 - x))
        )
    if inn and t < inn["land"] + 0.3:
        s = (t - inn["land"]) / 0.3
        return seat + Vector((0, 0, 0.10 * abs(math.sin(s * math.tau)) * (1 - s) ** 2)), rot
    if outt and t >= outt["eject"]:
        s = t - outt["eject"]
        if s > 0.9:
            return HIDE, rot
        if k == "d":  # thrown at the camera
            v = Vector((1.5, -11.0, 6.4))
            return seat + v * s + Vector((0, 0, -2.2 * s * s)), Euler(
                (math.radians(62) * min(1, s * 2.4), math.radians(-24) * min(1, s * 2.5), platter(t) - 20 * s)
            )
        side = -1
        hop = Vector((side * 9.5 * s * s, 1.2 * s * s, 2.6 * out(s, 0, 0.35) * 0.35 + 1.5 * s))
        return seat + hop, Euler(
            (math.radians(-10) * min(1, 3 * s), math.radians(side * 38) * min(1, 3 * s), platter(t) - 9 * s)
        )
    return seat, rot


# Room light takes the colour of the record that's on.
MOOD = {"a": "#ffa04a", "b": "#ff7468", "c": "#4aa8ff", "d": "#ff1a1e", "e": "#ffb45a"}
KEY = {"a": 1.0, "b": 0.95, "c": 1.0, "d": 1.5, "e": 0.9}


def mood(t):
    col, k = Vector(srgb(MOOD["a"])[:3]), KEY["a"]
    for ch in T.CHANGES:
        at = ch["needle"] or 22.9
        x = out(t, at - 0.05, at + (0.12 if ch["new"] == "d" else 0.7))
        col, k = col.lerp(Vector(srgb(MOOD[ch["new"]])[:3]), x), k + (KEY[ch["new"]] - k) * x
        if ch["old"] == "d":
            k *= 1 - 0.72 * (ease(t, 21.0, 21.2) - ease(t, 22.6, 23.4))
    if T.CHANGES[2]["needle"] <= t < T.CHANGES[3]["lift"]:  # lights hit on the beat
        k *= 0.45 + 1.15 * math.exp(-7 * T.beat(t)[1])
    return col, k


def look(cam, tgt, roll=0.0):
    q = (Vector(tgt) - Vector(cam)).to_track_quat("-Z", "Y").to_matrix().to_4x4()
    return Matrix.Translation(cam) @ q @ Matrix.Rotation(roll, 4, "Z")


def mix(u, v, x):
    return tuple(p + (q - p) * x for p, q in zip(u, v, strict=True))


def tabpoint(px, py):
    """World position of a point on the 1440 x 900 page."""
    return tab.matrix_world @ Vector(((px / 1440 - 0.5) * TW, 0, (0.5 - py / 900) * TH))


SPOTS = json.loads((TEX / "spots.json").read_text())


def camera(t):
    """Matrix, focal length, focus point, f-stop."""
    shot = [n for n, s in T.SHOTS if s <= t][-1]
    since = t - dict(T.SHOTS)[shot]
    if shot in ("deck", "deck2", "deck3", "fling"):
        near, far = ((0.0, -7.75, 4.80), (0.0, -0.58, 0.50)), ((0.0, -8.20, 5.10), (0.0, -0.55, 0.54))
        x = {
            "deck": ease(t, 0, 8.8),
            "deck2": 0.15 + 0.5 * ease(t, 12.2, 16),
            "deck3": 0.2,
            "fling": 1 - ease(t, 22.6, 25.0) * 0.85,
        }[shot]
        c, g = mix(near[0], far[0], x), mix(near[1], far[1], x)
        for ch in T.CHANGES:  # a knock when a record lands
            s = t - ch["land"]
            if 0 <= s < 0.5:
                c = (c[0], c[1], c[2] - 0.045 * math.exp(-9 * s) * math.cos(38 * s))
        roll = 0.0
        n, off = T.CHANGES[2]["needle"], T.CHANGES[3]["lift"]
        if n <= t < off:
            i, ago = T.beat(t)
            hit = math.exp(-11 * ago)
            c = (
                c[0] + 0.05 * hit * (-1) ** i,
                c[1] + 0.28 * hit + (0.45 * out(t, n, n + 0.25) if shot == "deck2" else 0.3),
                c[2],
            )
            roll = math.radians(1.1) * hit * (-1) ** i
        return look(c, g, roll), 46, (0.0, -0.9, 0.7), 2.2
    if shot == "needle":
        y, _ = arm(t)
        tip = Vector((P.x + ARM * math.cos(y), P.y + ARM * math.sin(y), PLAT + 0.05))
        c = tip + Vector((-1.35 + 0.25 * since, -1.55, 0.42))
        c.z += 0.04 * math.exp(-11 * T.beat(t)[1])
        return look(c, tip + Vector((0.12, 0.05, 0.06))), 58, tip, 4.0
    box = SPOTS["c-why" if shot == "page" else "d-dislike"]
    if shot == "page":
        tgt = tabpoint(box["x"] + box["width"] * 0.35, box["y"] + 12)
        x = ease(t, 8.8, 12.2)
        c = tgt + Vector((mix((0.30,), (0.10,), x)[0], mix((-2.70,), (-2.20,), x)[0], 0.14))
        return look(c, tgt), 50, tgt, 5.6
    tgt = tabpoint(box["x"] - 70, box["y"] - 40)
    c = tgt + Vector((0.30, -1.75 + 0.18 * since, 0.18))
    return look(c, tgt), 50, tgt, 4.0


def cursor_at(t):
    """Pointer position on the page, in page pixels."""
    b = SPOTS["d-dislike"]
    end = (b["x"] + b["width"] * 0.55, b["y"] + b["height"] * 0.6)
    x = ease(t, 19.9, 20.45)
    return end[0] - 250 * (1 - x), end[1] + 40 * (1 - x) - 60 * math.sin(math.pi * x) * 0.6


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

# ---------------------------------------------------------------- light, camera, render


def area(name, loc, tgt, size, power, color="#ffffff"):
    lamp = bpy.data.lights.new(name, "AREA")
    lamp.shape, lamp.size, lamp.size_y, lamp.energy, lamp.color = "RECTANGLE", *size, power, srgb(color)[:3]
    o = bpy.data.objects.new(name, lamp)
    S.collection.objects.link(o)
    o.matrix_world = look(loc, tgt)
    return lamp


soft = area("soft", (-4.2, -3.2, 5.6), (-0.3, 0, 0.8), (2.4, 2.4), 210, "#ffeedd")
rim = area("rim", (4.6, 2.6, 3.8), (0, 0.2, 0.9), (1.2, 3.0), 330)
back = area("back", (-5.0, 3.4, 2.2), (1.5, 4.6, 2.2), (0.8, 3.0), 260)
strip = area("strip", (0.6, 3.6, 5.2), (-0.4, 0.2, 0.9), (4.0, 0.35), 130, "#fff4e6")
fill = area("fill", (0.5, -8.6, 2.2), (0.3, -1.5, 2.4), (2.0, 1.2), 0, "#ffd9b0")
world = bpy.data.worlds.new("world")
S.world, world.use_nodes = world, True
next(n for n in world.node_tree.nodes if n.type == "BACKGROUND").inputs[0].default_value = (0.012, 0.010, 0.009, 1)

cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam"))
S.collection.objects.link(cam)
S.camera = cam
cam.data.dof.use_dof = True

order = json.loads((TEX / "display.json").read_text())
ON = [("a", -9)] + [(c["new"], c["land"]) for c in T.CHANGES[:3]] + [("e", 20.9)]


def place(t):
    y, p = arm(t)
    yaw.rotation_euler, pitch.rotation_euler = (0, 0, y), (0, p, 0)
    spin.rotation_euler = (0, 0, platter(t))
    for k, o in records.items():
        o.location, o.rotation_euler = record(k, t)
    col, k = mood(t)
    rim.color, rim.energy = col, 330 * k
    back.color, back.energy = col, 260 * k
    fill.energy = 420 * out(t, 20.95, 21.1) * (1 - ease(t, 21.9, 22.3))
    m, lens, focus, stop = camera(t)
    cam.matrix_world = m
    cam.data.lens, cam.data.dof.aperture_fstop = lens, stop
    cam.data.dof.focus_distance = max(0.2, -(m.inverted() @ Vector(focus)).z)
    cx, cy = cursor_at(t)
    showing = 19.9 <= t < 20.9
    ptr.location = ((cx / 1440 - 0.5) * TW, 0, (0.5 - cy / 900) * TH) if showing else (0, 1, 0)
    ptr.scale = (1, 1, 1) if not showing or abs(t - T.CLICK) > 0.08 else (0.82, 1, 0.82)


bpy.context.view_layer.update()


def keys(f):
    """Set the pose at a frame and its neighbours, so motion blur knows where everything is going."""
    moving = [yaw, pitch, spin, cam, ptr, *records.values()]
    cuts = {round(s * T.FPS) for _, s in T.SHOTS}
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
    dimg.image = image(TEX / "display" / order[f])
    song = [k for k, s in ON if s <= f / T.FPS][-1]
    simg.image = image(TEX / ("page-hover.png" if 20.40 <= f / T.FPS < 20.9 else f"page-{song}.png"))


def o_cut(f, g, cuts):
    return (g < f and f in cuts) or (g > f and g in cuts)


def curves(o):
    act = o.animation_data.action
    if hasattr(act, "fcurves"):
        return list(act.fcurves)
    return [fc for layer in act.layers for st in layer.strips for bag in st.channelbags for fc in bag.fcurves]


r = S.render
r.engine = "CYCLES"
r.resolution_x, r.resolution_y, r.resolution_percentage = 1920, 1080, a.scale
r.use_motion_blur, r.motion_blur_shutter = True, 0.5
r.use_persistent_data = True
r.image_settings.file_format = "PNG"
S.view_settings.view_transform = "AgX"
S.view_settings.look = "AgX - Medium High Contrast"
S.cycles.samples = a.samples
S.cycles.use_adaptive_sampling, S.cycles.adaptive_threshold = True, 0.03
S.cycles.use_denoising, S.cycles.denoiser = True, "OPENIMAGEDENOISE"
S.cycles.max_bounces, S.cycles.glossy_bounces, S.cycles.diffuse_bounces = 6, 4, 3
S.cycles.caustics_reflective = S.cycles.caustics_refractive = False
if a.gpu:
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.compute_device_type = "CUDA"
    prefs.get_devices()
    for d in prefs.devices:
        d.use = d.type == "CUDA"
    S.cycles.device = "GPU"

a.out.mkdir(parents=True, exist_ok=True)
if a.frames:
    todo = [int(x) for x in a.frames.split(",")]
else:
    lo, hi, *step = map(int, (a.range or f"0:{T.FRAMES}").split(":"))
    todo = list(range(lo, hi, *step))
for f in todo:
    dst = a.out / f"{f:04d}.png"
    if dst.exists() and not a.frames:
        continue
    keys(f)
    S.frame_set(f)
    r.filepath = str(dst)
    bpy.ops.render.render(write_still=True)
    print("done", f, flush=True)
