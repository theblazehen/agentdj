"""Table radio cut. Uses the turntable's page captures, display frames and studio.

blender -b --python launch/film/radio.py -- TEX OUT --range 0:900 --samples 16 [--gpu]
"""

import json
import math
import sys
from math import cos, pi, sin, tau
from pathlib import Path

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scene as studio
import timeline as T
from scene import block, cyl, ease, empty, look, mesh, principled, srgb

args = studio.parse_args()
tex = args.textures.resolve()
S = studio.reset_scene(T.FPS, T.FRAMES)
m = studio.materials(body_color="#e6decb")
finish = next(n for n in m.body.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
finish.inputs["Metallic"].default_value = 0.32
shots = dict(T.SHOTS)
last = T.CHANGES[-1]
lock_off = next(c["lift"] for c in T.CHANGES if c["lift"] > T.LOCK_AT)
# Each successive station is on the opposite side of the receiver. Units are MHz.
stations = dict(
    zip(
        (T.CHANGES[0]["old"], *(c["new"] for c in T.CHANGES)),
        (91.2, 104.8, 94.8, 101.0, 89.2, 106.8, 97.2),
        strict=True,
    )
)
face = (pi / 2, 0, 0)


def paint(name, color, rough=0.4, metal=0, emission=0):
    mat, bsdf = principled(name, color, rough, metal)
    if emission:
        bsdf.inputs["Emission Color"].default_value = srgb(color)
        bsdf.inputs["Emission Strength"].default_value = emission
    return mat


def spun():
    mat, bsdf = principled("lathe finish", "#ddd8cc", 0.28, metal=1)
    nt = mat.node_tree
    tangent = nt.nodes.new("ShaderNodeTangent")
    tangent.direction_type, tangent.axis = "RADIAL", "Z"
    nt.links.new(tangent.outputs[0], bsdf.inputs["Tangent"])
    bsdf.inputs["Anisotropic"].default_value = 0.84
    tc = nt.nodes.new("ShaderNodeTexCoord")
    rings = nt.nodes.new("ShaderNodeTexWave")
    rings.wave_type, rings.rings_direction = "RINGS", "Z"
    rings.inputs["Scale"].default_value = 76
    nt.links.new(tc.outputs["Object"], rings.inputs["Vector"])
    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Distance"].default_value, bump.inputs["Strength"].default_value = 0.0005, 0.24
    nt.links.new(rings.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    return mat


def crystal():
    mat = bpy.data.materials.new("polished dial glass")
    mat.use_nodes = True
    nt = mat.node_tree
    glass = nt.nodes.new("ShaderNodeBsdfGlass")
    glass.inputs["Roughness"].default_value = 0.004
    glass.inputs["IOR"].default_value = 1.48
    # Shadow rays pass straight through; camera rays see both interfaces.
    mix = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(nt.nodes.new("ShaderNodeLightPath").outputs["Is Shadow Ray"], mix.inputs[0])
    nt.links.new(glass.outputs[0], mix.inputs[1])
    nt.links.new(nt.nodes.new("ShaderNodeBsdfTransparent").outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], next(n for n in nt.nodes if n.type == "OUTPUT_MATERIAL").inputs["Surface"])
    return mat


def diffuser():
    mat, bsdf = principled("opal tuning scale", "#c37f3d", 0.68, bump=0.12, scale=240)
    nt = mat.node_tree
    split = nt.nodes.new("ShaderNodeSeparateXYZ")
    nt.links.new(nt.nodes.new("ShaderNodeTexCoord").outputs["Generated"], split.inputs[0])
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = ramp.color_ramp.elements[1].color = srgb("#8e3b0a")
    for position, color in ((0.14, "#ffae41"), (0.46, "#ffcf82"), (0.8, "#ffb44c")):
        ramp.color_ramp.elements.new(position).color = srgb(color)
    nt.links.new(split.outputs["Z"], ramp.inputs[0])
    nt.links.new(ramp.outputs[0], bsdf.inputs["Emission Color"])
    bsdf.inputs["Emission Strength"].default_value = 1.2
    # The light is inside a closed recess, not a light source for the room.
    mat.cycles.emission_sampling = "NONE"
    return mat, bsdf.inputs["Emission Strength"]


satin = spun()
graphite = paint("graphite", "#353535", 0.31, 0.62)
ink = paint("silk screened umber", "#29180e", 0.68)
orange = paint("vermilion lacquer", "#fc5112", 0.32, 0.13)
cloth, _ = principled("acoustic felt", "#171410", 0.92, bump=0.45, scale=100)
perforated, _ = principled("satin champagne", "#c0b299", 0.4, 0.58, bump=0.08)


def panel(name, w, h, radius, y, depth, x, z, mat, bevel):
    """A pressed face with an independent corner radius and edge break."""
    outline = []
    for j, (sx, sz) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
        for i in range(13):
            t = (j + i / 12) * pi / 2
            outline.append((sx * (w / 2 - radius) + radius * cos(t), sz * (h / 2 - radius) + radius * sin(t)))
    n = len(outline)
    vertices = [(u, v, w) for v in (0, depth) for u, w in outline]
    faces = [tuple(range(n)), tuple(reversed(range(n, n * 2)))]
    faces.extend((i, i + n, (i + 1) % n + n, (i + 1) % n) for i in range(n))
    obj = mesh(name, vertices, faces, mat, bevel)
    obj.location = x, y, z
    return obj


def cabinet():
    for x in (-2.28, 2.28):
        for y in (0.26, 1.1):
            cyl("rubber foot", 0.21, 0.135, (x, y, 0.0675), m.rubber, 0.028)
            cyl("foot collar", 0.219, 0.06, (x, y, 0.115), graphite, 0.009)
    panel("shell", 5.84, 3.02, 0.255, 0.17, 1.23, 0, 1.645, m.body, 0.068)
    panel("case seam", 5.796, 2.976, 0.233, 0.13, 0.075, 0, 1.645, graphite, 0.016)
    panel("faceplate", 5.84, 3.02, 0.255, -0.045, 0.193, 0, 1.645, m.body, 0.04)
    panel("bright trim", 5.46, 1.755, 0.105, -0.082, 0.05, 0, 2.135, m.metal, 0.015)
    panel("instrument housing", 5.411, 1.706, 0.086, -0.108, 0.032, 0, 2.135, graphite, 0.014)
    # Folded telescopic whip: the end rests in a sprung clip at the opposite end.
    for x in (-2.21, 2.21):
        cyl("antenna shoe", 0.107, 0.04, (x, 0.91, 3.17), graphite, 0.01)
        block("pivot", (0.093, 0.143, 0.142), (x, 0.91, 3.22), satin, 0.024)
        cyl("pivot pin", 0.027, 0.015, (x, 0.835, 3.232), m.dark, 0.004, rot=face)
    for x, r, length, mat in (
        (-1.32, 0.052, 1.79, satin),
        (0.001, 0.045, 0.86, m.metal),
        (1.408, 0.036, 1.968, m.metal),
        (2.394, 0.054, 0.112, graphite),
    ):
        cyl("aerial", r, length, (x, 0.91, 3.245), mat, 0.006, rot=(0, pi / 2, 0))
    for x in (-0.43, 0.43):
        cyl("ferrule", 0.056, 0.048, (x, 0.91, 3.245), satin, 0.004, rot=(0, pi / 2, 0))
    window = empty("readout", (0, -0.114, 2.528))
    img = studio.display_panel(m, window, width=5.21, cols=T.COLS)
    screen = next(n for n in img.id_data.nodes if n.type == "BSDF_PRINCIPLED")
    screen.inputs["Specular IOR Level"].default_value = 0.12
    return img


def print_scale(text, x, z, size):
    data = bpy.data.curves.new("transfer", "FONT")
    data.body, data.size, data.align_x, data.align_y = text, size, "CENTER", "CENTER"
    data.materials.append(ink)
    obj = bpy.data.objects.new(text, data)
    S.collection.objects.link(obj)
    obj.location, obj.rotation_euler = (x, -0.123, z), face


def position(mhz):
    return (mhz - 98) * 0.212


def scale():
    z = 1.694
    opal, lamp = diffuser()
    panel("scale well", 5.30, 0.711, 0.061, -0.115, 0.02, 0, z, m.rubber, 0.006)
    panel("lightbox", 5.23, 0.62, 0.041, -0.121, 0.009, 0, z, opal, 0.003)
    for i in range(201):
        x = position(88 + i / 10)
        major = i % 10 == 0
        length = 0.115 if major else (0.077 if i % 5 == 0 else 0.045)
        block("graduation", (0.009 if major else 0.004, 0.001, length), (x, -0.122, z + 0.223 - length / 2), ink)
        if i % 20 == 0:
            print_scale(str(88 + i // 10), x, z + 0.003, 0.171)
    print_scale("FM", -2.425, z + 0.004, 0.119)
    print_scale("MHz", 2.436, z + 0.003, 0.104)
    for side in (-1, 1):
        block("rule", (5.045, 0.001, 0.009), (0, -0.122, z + side * 0.228), ink)
        block("scale rail", (5.29, 0.075, 0.041), (0, -0.146, z + side * 0.321), graphite, 0.008)
        block("guide rod", (5.24, 0.02, 0.016), (0, -0.13, z + side * 0.286), m.brass, 0.007)
        block("end block", (0.042, 0.075, 0.647), (side * 2.628, -0.146, z), graphite, 0.009)
    for mhz in stations.values():
        x = position(mhz)
        mesh(
            "preset",
            [(x + dx, -0.123, z + dz) for dx, dz in ((-0.04, -0.195), (0.04, -0.195), (0, -0.127))],
            [(0, 1, 2)],
            ink,
        )
    carriage = empty("dial cord", (0, -0.155, z))
    block("needle", (0.043, 0.021, 0.578), (0, 0, 0), paint("scarlet", "#e91804", emission=0.48), 0.005, carriage)
    block(
        "needle glint",
        (0.009, 0.003, 0.526),
        (-0.007, -0.011, 0),
        paint("illuminated filament", "#ffac3b", emission=3.1),
        0.001,
        carriage,
    )
    for side in (-1, 1):
        block("runner", (0.154, 0.034, 0.061), (0, 0, side * 0.266), m.brass, 0.007, carriage)
        block("index tab", (0.103, 0.01, 0.042), (0, -0.018, side * 0.266), orange, 0.004, carriage)
    panel("glass", 5.29, 0.685, 0.04, -0.211, 0.024, 0, z, crystal(), 0.009)
    return carriage, lamp


def diaphragm(x, z, driver, paper):
    """Revolve a paper cone and domed dust cap, with a rolled rubber suspension."""
    segments = 96
    profile = [
        (0.410, 0.081),
        (0.391, 0.09),
        (0.381, 0.112),
        (0.362, 0.125),
        (0.339, 0.112),
        (0.330, 0.100),
        (0.315, 0.107),
        (0.284, 0.105),
        (0.148, 0.080),
        (0.120, 0.077),
        (0.106, 0.086),
        (0.078, 0.103),
        (0.039, 0.113),
        (0.012, 0.116),
    ]
    unit = [(cos(tau * i / segments), sin(tau * i / segments)) for i in range(segments)]
    vertices = [(x + a * r, -depth, z + b * r) for r, depth in profile for a, b in unit]
    faces = []
    for start in range(0, len(vertices) - segments, segments):
        for i in range(segments):
            a, b = start + i, start + (i + 1) % segments
            faces.append((a, b, b + segments, a + segments))
    faces.append(tuple(range(len(vertices) - segments, len(vertices))))
    cone = mesh("paper cone", vertices, faces, paper, parent=driver)
    cone.data.materials.append(m.rubber)
    cone.data.materials.append(cloth)
    for polygon in cone.data.polygons:
        if polygon.index < 5 * segments:
            polygon.material_index = 1
        elif polygon.index >= 9 * segments:
            polygon.material_index = 2


def speaker():
    """Stamped sheet with hexagonal cells, a rolled edge at each hole, and a moving driver behind it."""
    cx, z = -0.866, 0.778
    panel("grille rim", 3.647, 0.922, 0.149, -0.063, 0.027, cx, z, m.metal, 0.009)
    panel("baffle", 3.609, 0.886, 0.129, -0.069, 0.013, cx, z, cloth, 0.005)
    driver = empty("full range")
    paper, _ = principled("pressed paper", "#787168", 0.88, bump=0.26, scale=170)
    for x in (cx - 0.86, cx + 0.86):
        diaphragm(x, z, driver, paper)
    verts, faces = [], []
    pitch = 0.054
    # Each hexagon abuts six neighbours. Split each side in three for a round bore.
    outer = []
    for k in range(6):
        a = (k + 0.5) * tau / 6
        b = a + tau / 6
        for i in range(3):
            s = i / 3
            outer.append(tuple((fn(a) * (1 - s) + fn(b) * s) * pitch / 3**0.5 for fn in (cos, sin)))
    n = len(outer)
    for row in range(-8, 9):
        for col in range(-32, 33):
            u, v = pitch * (col + (row % 2) * 0.5), pitch * row * 3**0.5 / 2
            if abs(u) > 1.74 - 0.061 * (abs(row) == 8):
                continue
            base = len(verts)
            for r, y in ((0, -0.17), (0.022, -0.17), (0.019, -0.166), (0.019, -0.15)):
                for dx, dz in outer:
                    f = r / math.hypot(dx, dz) if r else 1
                    verts.append((cx + u + f * dx, y, z + v + f * dz))
            for _j in range(3):
                for i in range(n):
                    p, q = base + i, base + (i + 1) % n
                    faces.append((p, q, q + n, p + n))
                base += n
    mesh("perforated grille", verts, faces, perforated)
    for side in (-1, 1):
        block("hem", (3.526, 0.117, 0.047), (cx, -0.114, z + side * 0.415), perforated, 0.013)
        block("hem", (0.071, 0.117, 0.82), (cx + side * 1.751, -0.114, z), perforated, 0.019)
    return driver


def knob(x, r, tuning):
    z = 0.777
    shaft = empty("tuning" if tuning else "volume", (x, -0.045, z))
    shaft.rotation_euler = face
    cap = orange if tuning else graphite
    for radius, depth, y, mat in (
        (r + 0.035, 0.018, 0.006, m.rubber),
        (r + 0.019, 0.031, 0.027, satin),
        (r - 0.008, 0.055, 0.065, graphite),
        (r, 0.163, 0.169, m.metal),
        (r - 0.022, 0.023, 0.254, cap),
        (r * 0.72, 0.011, 0.268, satin),
    ):
        cyl("hub", radius, depth, (0, 0, y), mat, min(0.012, depth * 0.38), shaft)
    verts = []
    count = 240 if tuning else 144
    for j in range(count):
        radius, a = r + (0.006 if j % 2 else -0.002), tau * j / count
        verts.extend((radius * cos(a), radius * sin(a), d) for d in (0.112, 0.219))
    mesh(
        "fluted edge",
        verts,
        [(j, (j + 2) % len(verts), (j + 3) % len(verts), j + 1) for j in range(0, len(verts), 2)],
        satin,
        parent=shaft,
    )
    block(
        "inlaid pointer", (0.024, r * 0.46, 0.009), (0, r * 0.628, 0.276), m.rubber if tuning else orange, 0.004, shaft
    )
    for i in range(25):
        angle = (i - 12) * pi / 16
        length = 0.047 if i % 4 == 0 else 0.022
        d = r + 0.06 + length / 2
        mark = block("scale", (0.011, 0.002, length), (x + d * sin(angle), -0.046, z + d * cos(angle)), m.dark)
        mark.rotation_euler.y = angle
    return shaft


def retune(t):
    mhz = stations[T.CHANGES[0]["old"]]
    for c in T.CHANGES:
        if t < c["lift"]:
            break
        end = c["needle"] if c["needle"] is not None else c["land"]
        mhz = stations[c["new"]]
        if t < end:
            start = stations[c["old"]]
            u = (t - c["lift"]) / (end - c["lift"])
            # The final two flicks spend less of their travel under tension.
            crest = 0.46 if c["throw"] == "camera" else 0.77
            x = 1.036 * ease(u, 0, crest) - 0.036 * ease(u, crest, 1)
            return start + (mhz - start) * x
    return mhz


def camera(t):
    shot = studio.shot_at(t)
    if shot in ("page", "click"):
        return tab.page_camera(t)
    if shot == "needle":
        v = ease(t, shots[shot], shots["deck3"])
        target = Vector((needle.location.x, -0.155, 1.692))
        eye = target + Vector((-1.76 + 1.03 * v, -1.79, 0.37 - 0.31 * v))
        return look(eye, target, 0.074), 65, target, 1.15
    center = (0, -0.09, 1.67)
    roll = 0
    if shot == "deck":
        v = ease(t, 0, shots["page"])
        eye = (2.73 - 3.83 * v, -10.82 + 1.26 * v, 4.035 - 1.98 * v)
        center = (0.12 - 0.19 * v, -0.09, 1.71 + 0.088 * v)
    elif shot == "deck2":
        v = ease(t, shots[shot], shots["needle"])
        eye = (-4.64 + 1.11 * v, -9.65, 1.02 + 0.49 * v)
        center = (-0.26, -0.09, 1.67)
    elif shot == "deck3":
        v = ease(t, shots[shot], shots["click"])
        eye = (3.32 - 3.18 * v, -10.33 + 0.63 * v, 3.6 - 1.76 * v)
        center = (0.149 * (1 - v), -0.09, 1.72 + 0.062 * v)
    else:
        # A whip along the tuning cord. Follow the flying index in extreme close-up,
        # pitching back upright just as the second line begins to type.
        v = ease(t, shots[shot], shots[shot] + 0.91)
        w = ease(t, last["land"], T.END - 1)
        eye = ((needle.location.x + 0.44) * (1 - v), -1.1 - 8.39 * v + 1.11 * w, 1.36 + 1.3 * v - 0.5 * w)
        center = (needle.location.x * (1 - v), -0.15, 1.69 + 0.12 * v + 0.32 * w)
        roll = -0.44 * (1 - v)
    return look(eye, center, roll), 54, center, None


def pose(t):
    mhz = retune(t)
    needle.location.x = position(mhz)
    tuning.rotation_euler.y = (mhz - 98) * 0.41
    tab.place(t)
    matrix, lens, focus, stop = camera(t)
    cam.matrix_world = matrix
    cam.data.lens, cam.data.dof.use_dof = lens, stop is not None
    if stop is not None:
        cam.data.dof.aperture_fstop = stop
        cam.data.dof.focus_distance = -(matrix.inverted() @ Vector(focus)).z
    pulse = 0
    if T.LOCK_AT <= t < lock_off:
        i, elapsed = T.beat(t)
        pulse = math.exp(-9 * elapsed) * (1 if not i % 2 else 0.66)
    cones.location.y = -0.019 * pulse
    lamp.default_value = 1.19 + 0.41 * pulse
    color, power = tab.mood(t)
    studio.set_lights(lights, color, power)
    lights.back.energy *= 0.63


def setup(f):
    moving = (cam, needle, tuning, cones, tab.ptr)
    for obj in moving:
        obj.animation_data_clear()
    for g in (f - 1, f, f + 1):
        pose((f if studio.o_cut(f, g, cuts) else g) / T.FPS)
        for obj in moving:
            obj.keyframe_insert("location", frame=g)
            obj.keyframe_insert("rotation_quaternion" if obj is cam else "rotation_euler", frame=g)
    for obj in moving:
        for curve in studio.curves(obj):
            for key in curve.keyframe_points:
                key.interpolation = "LINEAR"
    pose(f / T.FPS)
    # Short shutter on a flick so the thin pointer doesn't disappear against the scale.
    travel = abs(position(retune((f + 1) / T.FPS)) - position(retune((f - 1) / T.FPS))) / 2
    S.render.motion_blur_shutter = 0.45 / max(1.0, travel / 0.095)
    display.image = studio.image(tex / "display" / order[f])
    tab.update(f / T.FPS)


studio.room(m, speaker_x=8.0)
tab = studio.tablet(m, tex)
tab.obj.location = (6.81, -0.87, 1.34)
display = cabinet()
needle, lamp = scale()
cones = speaker()
knob(1.39, 0.221, False).rotation_euler.y = -0.82
tuning = knob(2.202, 0.373, True)
lights = studio.lighting(S)
studio.area("bounce card", (4.61, -4.9, 4.2), (0, 0, 1.42), (2.1, 3.2), 216, "#fff4e6")
# A high, narrow skylight keeps the reflection above the numbers on the skip close-up.
sky = studio.area("skylight", (-2.3, -5.7, 6.68), (0, 0, 1.62), (3.26, 1.5), 152, "#fff7ec")
sky.shape = "ELLIPSE"
cam = studio.camera_object(S)
cam.rotation_mode = "QUATERNION"
cuts = {round(s * T.FPS) for _, s in T.SHOTS}
order = json.loads((tex / "display.json").read_text())
bpy.context.view_layer.update()
studio.render_settings(S, samples=args.samples, scale=args.scale, gpu=args.gpu)
S.cycles.transmission_bounces = 4
studio.render_frames(S, args, setup)
