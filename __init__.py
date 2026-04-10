bl_info = {
    "name": "AE Motion Design",
    "author": "AE Motion Design Add-on",
    "version": (4, 3, 0),
    "blender": (4, 0, 0),
    "location": "Dope Sheet editor  ▸  enable 'AE' toggle in header",
    "description": "After Effects-style standalone timeline inside the Dopesheet editor",
    "category": "Animation",
}

# ─────────────────────────────────────────────────────────────────────────────
#  STANDALONE AE EDITOR — HOW IT WORKS
#
#  Blender 4.x cannot register new SpaceTypes from Python, so we fully take
#  over an existing Dopesheet editor area:
#
#    1. Split any area → set type to "Dope Sheet".
#    2. Click the "AE" toggle in the header.
#
#  When AE mode is ON the entire editor is replaced visually:
#    • Header   — monkey-patched: shows ONLY AE controls, zero native chrome.
#    • WINDOW   — GPU-drawn timeline bars, time ruler, playhead.
#    • CHANNELS — GPU-drawn layer label strip.
#
#  Every other Dopesheet area is completely unaffected because all draw
#  callbacks first check _ae_overlay_active() before doing anything.
#
#  FRAME-0 RULE
#  scene.frame_start is always 0.  Even if the user pans the view left, a
#  solid "wall" is painted over the negative-frame zone so it can never be
#  mistaken for usable content.  The playhead and all in/out points are also
#  clamped to max(0, frame) at every entry point.
# ─────────────────────────────────────────────────────────────────────────────

import bpy
import gpu
import blf
from gpu_extras.batch import batch_for_shader
from bpy.props import (
    StringProperty, IntProperty, FloatProperty,
    BoolProperty, EnumProperty, CollectionProperty, FloatVectorProperty
)
from bpy.types import PropertyGroup, Operator, UIList, Panel

# ─────────────────────────────────────────────
#  CONSTANTS
# ─────────────────────────────────────────────
ROW_H   = 28
EDGE_PX = 8
RULER_H = 36    # Height increased to fully hide native Blender ticks

AE_SPACE = 'DOPESHEET_EDITOR'

# Palette — dark AE aesthetic
_C_BG_MAIN   = (0.082, 0.082, 0.090, 1.0)
_C_BG_CHAN   = (0.100, 0.100, 0.110, 1.0)
_C_BG_RULER  = (0.130, 0.130, 0.140, 1.0)
_C_BG_HEADER = (0.118, 0.118, 0.130, 1.0)
_C_SEAM      = (0.050, 0.050, 0.050, 1.0)
_C_WALL      = (0.052, 0.052, 0.058, 1.0)   # negative-frame zone
_C_WALL_LINE = (0.300, 0.300, 0.360, 0.70)  # frame-0 boundary


def _ui_scale():
    return bpy.context.preferences.system.ui_scale if bpy.context else 1.0

def _row_h():
    return max(20, int(ROW_H * _ui_scale()))


TYPE_COLORS = {
    'TEXT':   (1.00, 0.78, 0.27),   # #FAC775
    'SHAPE':  (0.36, 0.79, 0.65),   # #5DCAA5
    'CAMERA': (0.50, 0.47, 0.87),   # #7F77DD
    'LIGHT':  (0.94, 0.62, 0.15),   # #EF9F27
    'NULL':   (0.53, 0.53, 0.50),   # #888780
    'OBJECT': (0.22, 0.54, 0.87),   # #378ADD
}
TYPE_ABBR = {
    'TEXT': 'T', 'SHAPE': 'SH', 'CAMERA': 'CA',
    'LIGHT': 'LT', 'NULL': 'NL', 'OBJECT': 'OB',
}
TYPE_ICON = {
    'TEXT': 'FONT_DATA', 'SHAPE': 'CURVE_DATA', 'CAMERA': 'CAMERA_DATA',
    'LIGHT': 'LIGHT', 'NULL': 'EMPTY_AXIS', 'OBJECT': 'OBJECT_DATA',
}
BLEND_MODES = [
    ('NORMAL',   'Normal',   '', 0), ('ADD',      'Add',      '', 1),
    ('MULTIPLY', 'Multiply', '', 2), ('SCREEN',   'Screen',   '', 3),
    ('OVERLAY',  'Overlay',  '', 4), ('DARKEN',   'Darken',   '', 5),
    ('LIGHTEN',  'Lighten',  '', 6),
]


# ─────────────────────────────────────────────
#  PROPERTY GROUPS
# ─────────────────────────────────────────────

def _on_ae_toggle(self, context):
    for area in (context.screen.areas if context.screen else []):
        if area.type == AE_SPACE:
            area.tag_redraw()


class AE_LayerItem(PropertyGroup):
    obj_name:    StringProperty(name="Object", default="")
    layer_in:    IntProperty(name="In",  default=0,   min=0)
    layer_out:   IntProperty(name="Out", default=100, min=1)
    solo:        BoolProperty(name="Solo",   default=False)
    locked:      BoolProperty(name="Locked", default=False)
    muted:       BoolProperty(name="Muted",  default=False)
    label_color: FloatVectorProperty(
        name="Color", subtype='COLOR',
        default=(0.25, 0.62, 1.0), min=0.0, max=1.0, size=3
    )
    layer_type: EnumProperty(
        name="Type",
        items=[
            ('OBJECT', 'Object', '', 'OBJECT_DATA', 0),
            ('TEXT',   'Text',   '', 'FONT_DATA',   1),
            ('SHAPE',  'Shape',  '', 'CURVE_DATA',  2),
            ('CAMERA', 'Camera', '', 'CAMERA_DATA', 3),
            ('LIGHT',  'Light',  '', 'LIGHT',       4),
            ('NULL',   'Null',   '', 'EMPTY_AXIS',  5),
        ],
        default='OBJECT'
    )
    blend_mode:  EnumProperty(name="Mode", items=BLEND_MODES, default='NORMAL')
    parent_name: StringProperty(name="Parent", default="")


class AE_CompSettings(PropertyGroup):
    comp_name:          StringProperty(name="Comp",  default="Main Comp")
    width:              IntProperty(name="W",         default=1920, min=1)
    height:             IntProperty(name="H",         default=1080, min=1)
    fps:                FloatProperty(name="FPS",     default=30.0, min=1.0)
    duration:           IntProperty(name="Duration",  default=150,  min=1)
    layers:             CollectionProperty(type=AE_LayerItem)
    active_layer_index: IntProperty(name="Active Layer", default=0)
    show_ae_timeline:   BoolProperty(
        name="AE Mode",
        description="Switch this Dopesheet area into standalone AE Motion mode",
        default=False,
        update=_on_ae_toggle,
    )
    # NEW: Tracks where the blue line goes when dragging layers
    drag_dest_index:    IntProperty(default=-1)

# ─────────────────────────────────────────────
#  HELPERS
# ─────────────────────────────────────────────

def get_row_y(region_h, i):
    return region_h - RULER_H - _row_h() * (i + 1)

def frame_to_px(region, frame):
    x, _ = region.view2d.view_to_region(frame, 0, clip=False)
    return x

def px_to_frame(region, px):
    f, _ = region.view2d.region_to_view(px, 0)
    return int(round(f))

def redraw_ae(context):
    for area in context.screen.areas:
        if area.type == AE_SPACE:
            area.tag_redraw()

def frames_to_timecode(frame, fps):
    fps     = max(1.0, float(fps))
    total_s = int(frame / fps)
    h, rem  = divmod(total_s, 3600)
    m, s    = divmod(rem, 60)
    ff      = int(frame % fps)
    return f"{h:02d}:{m:02d}:{s:02d}:{ff:02d}"

def frames_to_seconds_label(frame, fps):
    return frames_to_timecode(frame, fps)

def frames_to_mmss(frame, fps):
    return frames_to_timecode(frame, fps)

def ae_frame_change_handler(scene):
    if not hasattr(scene, 'ae_comp'):
        return
    comp        = scene.ae_comp
    frame       = scene.frame_current
    solo_active = any(l.solo for l in comp.layers if l.obj_name in scene.objects)
    for layer in comp.layers:
        obj = scene.objects.get(layer.obj_name)
        if obj is None or layer.locked:
            continue
        in_range = layer.layer_in <= frame < layer.layer_out
        if layer.muted:
            obj.hide_viewport = obj.hide_render = False
            continue
        show = (layer.solo and in_range) if solo_active else in_range
        obj.hide_viewport = obj.hide_render = not show


# ─────────────────────────────────────────────
#  GPU HELPERS
# ─────────────────────────────────────────────

_shader = None

def get_shader():
    global _shader
    if _shader is None:
        _shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    return _shader

def _rect(sh, x, y, w, h, color):
    if w <= 0 or h <= 0:
        return
    verts = [(x, y), (x+w, y), (x+w, y+h), (x, y+h)]
    b = batch_for_shader(sh, 'TRI_FAN', {"pos": verts})
    sh.bind(); sh.uniform_float("color", color); b.draw(sh)


# ─────────────────────────────────────────────
#  OVERLAY GUARD  — never remove this
# ─────────────────────────────────────────────

_draw_handle_window   = None
_draw_handle_channels = None
_draw_handle_header   = None
_original_header_draw = None   # native DOPESHEET_HT_header.draw stored here


def _ae_overlay_active(ctx):
    if ctx.space_data is None or ctx.space_data.type != AE_SPACE:
        return False
    scene = ctx.scene
    return hasattr(scene, 'ae_comp') and scene.ae_comp.show_ae_timeline


# ─────────────────────────────────────────────
#  HEADER BACKGROUND (PRE_PIXEL on HEADER)
#  Paints a flat dark fill behind the Blender
#  header widgets so the AE header looks custom.
# ─────────────────────────────────────────────

def draw_ae_header_bg():
    ctx = bpy.context
    if not _ae_overlay_active(ctx):
        return
    region = ctx.region
    if region is None or region.type != 'HEADER':
        return
    sh = get_shader()
    gpu.state.blend_set('ALPHA')
    _rect(sh, 0, 0, region.width, region.height, _C_BG_HEADER)
    _rect(sh, 0, 0, region.width, 1, (0.04, 0.04, 0.05, 1.0))   # bottom border
    gpu.state.blend_set('NONE')


# ─────────────────────────────────────────────
#  MONKEY-PATCHED DOPESHEET HEADER
#
#  AE OFF → original Dopesheet header + our tiny "AE" toggle appended
#  AE ON  → ONLY our custom AE header; native Dopesheet chrome is gone
# ─────────────────────────────────────────────

def _ae_patched_header_draw(self, context):
    layout = self.layout
    scene  = context.scene

    if not hasattr(scene, 'ae_comp'):
        if _original_header_draw:
            _original_header_draw(self, context)
        return

    comp = scene.ae_comp

    if not comp.show_ae_timeline:
        # ── NATIVE MODE ──────────────────────────────────────────────────
        if _original_header_draw:
            _original_header_draw(self, context)
        layout.separator(factor=0.8)
        layout.prop(comp, "show_ae_timeline", text="AE", icon='SEQUENCE', toggle=True)
        return

    # ── AE STANDALONE MODE — only our controls, no Dopesheet chrome ──────
    row = layout.row(align=True)

    # ① Badge
    row.label(text="AE Motion", icon='SEQUENCE')
    row.separator(factor=0.6)

    # ② Two-line timecode
    fps = max(1.0, comp.fps)
    tc  = frames_to_mmss(max(0, scene.frame_current), fps)
    col = row.column(align=True)
    col.scale_y = 0.52
    col.label(text=f"{max(0, scene.frame_current):05d}")
    col.label(text=tc)
    row.separator(factor=0.5)

    # ③ Playback controls
    sub = row.row(align=True)
    sub.operator("screen.frame_jump",     text="", icon='REW').end = False
    sub.operator("screen.keyframe_jump",  text="", icon='PREV_KEYFRAME').next = False
    sub.operator("screen.animation_play", text="", icon='PLAY_REVERSE').reverse = True
    sub.operator("screen.animation_play", text="", icon='PLAY')
    sub.operator("screen.keyframe_jump",  text="", icon='NEXT_KEYFRAME').next = True
    sub.operator("screen.frame_jump",     text="", icon='FF').end = True
    row.separator(factor=0.7)

    # ④ In / Out
    row.operator("ae.set_in_point",  text="[ In",  emboss=True)
    row.operator("ae.set_out_point", text="Out ]", emboss=True)
    row.separator(factor=0.7)

    # ⑤ Comp + new
    row.label(text=comp.comp_name, icon='SCENE_DATA')
    row.operator("ae.new_comp", text="", icon='ADD')
    row.separator(factor=0.8)

    # ⑥ Work-area frame range  (Start always reads 0)
    row.prop(scene, "frame_start", text="Start")
    row.prop(scene, "frame_end",   text="End")
    row.separator(factor=1.0)

    # ⑦ AE toggle — click to exit AE mode
    row.prop(comp, "show_ae_timeline", text="AE", icon='SEQUENCE', toggle=True)


# ─────────────────────────────────────────────
#  TIME RULER
# ─────────────────────────────────────────────

def draw_time_ruler(region, scene, comp, sh):
    W         = region.width
    H         = region.height
    fps       = max(1.0, comp.fps)
    ruler_bot = H - RULER_H

    # Ruler background
    _rect(sh, 0, ruler_bot, W, RULER_H, _C_BG_RULER)
    _rect(sh, 0, ruler_bot - 1, W, 1, _C_SEAM)

    # Visible frame range
    f_left,  _ = region.view2d.region_to_view(0, 0)
    f_right, _ = region.view2d.region_to_view(W, 0)
    f_left  = int(f_left)
    f_right = int(f_right) + 1
    span    = max(1, f_right - f_left)

    # Adaptive interval: aim for ~60 px per major tick
    px_per_frame = W / max(1, span)
    tick_interval = 5
    for c in [1, 2, 3, 5, 10, 15, 30, 60, 90, 150, 300, 600, 900, 1800]:
        if px_per_frame * c >= 60:
            tick_interval = c
            break

    fps_int = max(1, int(round(fps)))
    fid     = 0
    blf.size(fid, 9)

    # Draw ticks — start clamped to 0
    start = (f_left // tick_interval) * tick_interval
    f = max(0, start)
    while f <= f_right:
        x        = frame_to_px(region, f)
        is_min   = (f > 0 and f % (fps_int * 60) == 0)
        is_sec   = (f % fps_int == 0)
        is_major = (f % (tick_interval * 5) == 0)

        if is_min:
            _rect(sh, x, ruler_bot, 1, RULER_H - 2, (0.80, 0.80, 0.80, 1.0))
            blf.color(fid, 1.0, 1.0, 1.0, 1.0)
            blf.position(fid, x + 3, ruler_bot + 8, 0)
            blf.draw(fid, frames_to_timecode(f, fps))
        elif is_sec:
            _rect(sh, x, ruler_bot, 1, RULER_H - 2, (0.55, 0.55, 0.55, 0.9))
            blf.color(fid, 0.85, 0.85, 0.85, 0.9)
            blf.position(fid, x + 3, ruler_bot + 6, 0)
            blf.draw(fid, frames_to_timecode(f, fps))
        elif is_major:
            _rect(sh, x, ruler_bot, 1, RULER_H // 2, (0.40, 0.40, 0.40, 0.7))
            blf.color(fid, 0.55, 0.55, 0.55, 0.7)
            blf.position(fid, x + 2, ruler_bot + 4, 0)
            blf.draw(fid, str(f))
        else:
            _rect(sh, x, ruler_bot, 1, RULER_H // 3, (0.28, 0.28, 0.28, 0.6))

        f += tick_interval

    # ── Frame-0 wall in ruler ──────────────────────────────────────────────
    x0 = frame_to_px(region, 0)
    if x0 > 1:
        # Pitch black with a stark red start line
        _rect(sh, 0, ruler_bot, int(x0) - 1, RULER_H, (0.01, 0.01, 0.01, 1.0))
        _rect(sh, max(0, int(x0) - 1), ruler_bot, 2, RULER_H, (0.9, 0.1, 0.1, 0.8))
        blf.size(fid, 9); blf.color(fid, 0.8, 0.2, 0.2, 0.65)
        blf.position(fid, max(5, int(x0) - 110), ruler_bot + 6, 0)
        blf.draw(fid, " ")

    # ── Playhead (clamped ≥ 0) ────────────────────────────────────────────
    cf   = max(0, scene.frame_current)
    cf_x = frame_to_px(region, cf)

    _rect(sh, cf_x - 5, ruler_bot, 11, RULER_H, (0.98, 0.78, 0.0, 0.18))
    _rect(sh, cf_x - 1, ruler_bot,  2, RULER_H, (0.98, 0.78, 0.0, 0.92))

    blf.size(fid, 9);  blf.color(fid, 1.0, 0.90, 0.2, 1.0)
    blf.position(fid, cf_x + 3, ruler_bot + RULER_H - 12, 0); blf.draw(fid, str(cf))
    blf.size(fid, 8);  blf.color(fid, 1.0, 0.85, 0.4, 0.85)
    blf.position(fid, cf_x + 3, ruler_bot + 2, 0); blf.draw(fid, frames_to_timecode(cf, fps))
# ─────────────────────────────────────────────
#  GPU DRAW — WINDOW (timeline bars)
# ─────────────────────────────────────────────

def draw_ae_bars():
    ctx = bpy.context
    if not _ae_overlay_active(ctx):
        return
    region = ctx.region
    if region is None or region.type != 'WINDOW':
        return

    scene  = ctx.scene
    comp   = scene.ae_comp
    W, H   = region.width, region.height
    frame  = max(0, scene.frame_current)
    sh     = get_shader()
    rh     = _row_h()

    gpu.state.blend_set('ALPHA')

    # Full background — erases native Dopesheet content
    _rect(sh, 0, 0, W, H, _C_BG_MAIN)

    # Layer bars
    if comp.layers:
        for i, layer in enumerate(comp.layers):
            y        = get_row_y(H, i)
            in_range = layer.layer_in <= frame < layer.layer_out
            r, g, b  = TYPE_COLORS.get(layer.layer_type, (0.3, 0.6, 1.0))
            x_in     = frame_to_px(region, layer.layer_in)
            x_out    = frame_to_px(region, layer.layer_out)
            bw       = x_out - x_in

            if bw > 1:
                a = 0.22 if layer.muted else (0.88 if in_range else 0.48)
                _rect(sh, x_in,    y+2,       bw,   rh-4,  (r*.45, g*.45, b*.45, a))
                _rect(sh, x_in,    y+rh-5,    bw,   3,     (r,     g,     b,     a))
                _rect(sh, x_in+2,  y+4,       bw-4, rh-12, (r*.7,  g*.7,  b*.7,  a*0.25))
                hc = (r, g, b, 1.0) if in_range else (r*.55, g*.55, b*.55, 0.65)
                _rect(sh, x_in,    y+2, 3, rh-4, hc)
                _rect(sh, x_out-3, y+2, 3, rh-4, hc)

            _rect(sh, 0, y, W, 1, _C_SEAM)

        # Playhead needle
        cf_x  = frame_to_px(region, frame)
        top_y = get_row_y(H, 0) + rh
        _rect(sh, cf_x-1, top_y - len(comp.layers)*rh, 2, len(comp.layers)*rh,
              (0.98, 0.78, 0.0, 0.72))

    # ── Frame-0 wall ───────────────────────────────────────────────────────
    x0 = frame_to_px(region, 0)
    if x0 > 1:
        wall_w = int(x0) - 1
        _rect(sh, 0, 0, wall_w, H, (0.01, 0.01, 0.01, 1.0)) # Pitch black
        _rect(sh, max(0, wall_w), 0, 2, H, (0.9, 0.1, 0.1, 0.8)) # Red start line

        fid = 0; blf.size(fid, 14); blf.color(fid, 0.8, 0.2, 0.2, 0.3)
        blf.position(fid, max(10, wall_w - 130), H // 2, 0)
        blf.draw(fid, " ")

    # ── Ruler (always on top) ──────────────────────────────────────────────
    draw_time_ruler(region, scene, comp, sh)

    gpu.state.blend_set('NONE')

    # In-bar labels (crisp text after blend reset)
    if comp.layers:
        fid = 0; blf.size(fid, 10); x0_safe = max(0, frame_to_px(region, 0))
        for i, layer in enumerate(comp.layers):
            y     = get_row_y(H, i)
            x_in  = frame_to_px(region, layer.layer_in)
            x_out = frame_to_px(region, layer.layer_out)
            if x_out - x_in > 60:
                label_x = max(x_in, x0_safe) + 6
                blf.color(fid, 1.0, 1.0, 1.0, 0.40)
                blf.position(fid, label_x, y + int(rh * 0.32), 0)
                blf.draw(fid, f"{layer.layer_in}–{layer.layer_out}")
                
# ─────────────────────────────────────────────
#  GPU DRAW — CHANNELS (label strip)
# ─────────────────────────────────────────────

def draw_ae_labels():
    ctx = bpy.context
    if not _ae_overlay_active(ctx):
        return
    region = ctx.region
    if region is None or region.type != 'CHANNELS':
        return

    scene = ctx.scene
    comp  = scene.ae_comp
    if not comp.layers:
        return

    W, H  = region.width, region.height
    sh    = get_shader()
    frame = max(0, scene.frame_current)
    rh    = _row_h()

    gpu.state.blend_set('ALPHA')

    _rect(sh, 0, 0, W, H, _C_BG_CHAN)

    # Ruler-height placeholder
    _rect(sh, 0, H - RULER_H, W, RULER_H, _C_BG_RULER)
    _rect(sh, 0, H - RULER_H - 1, W, 1, _C_SEAM)
    _rect(sh, W - 2, 0, 2, H, (0.07, 0.07, 0.08, 1.0))  # right-edge separator

    for i, layer in enumerate(comp.layers):
        y         = get_row_y(H, i)
        is_active = (i == comp.active_layer_index)
        in_range  = layer.layer_in <= frame < layer.layer_out
        r, g, b   = TYPE_COLORS.get(layer.layer_type, (0.3, 0.6, 1.0))

        bg = (0.15, 0.21, 0.30, 1.0) if is_active else (0.12, 0.12, 0.13, 1.0)
        _rect(sh, 0, y, W, rh-1, bg)
        if is_active:
            _rect(sh, 0, y, 3, rh-1, (r, g, b, 1.0))

        badge_h = rh - 12
        _rect(sh, 6, y+5, 22, badge_h, (r*.25, g*.25, b*.25, 1.0))
        _rect(sh, 6, y+5, 22, 2,       (r, g, b, 1.0))

        dot_y, dot_x = y + rh//2 - 4, W - 44
        if layer.solo:   _rect(sh, dot_x,    dot_y, 7, 7, (1.0, 0.85, 0.0, 1.0))
        if layer.muted:  _rect(sh, dot_x+12, dot_y, 7, 7, (0.85, 0.18, 0.18, 1.0))
        if layer.locked: _rect(sh, dot_x+24, dot_y, 7, 7, (0.50, 0.50, 0.50, 1.0))
        if in_range:
            _rect(sh, W-5, y+4, 3, rh-10, (r, g, b, 1.0))

        _rect(sh, 0, y, W, 1, _C_SEAM)
        
        # Draw blue drop-target line if we are reordering
        if getattr(comp, "drag_dest_index", -1) == i:
            _rect(sh, 0, y + rh - 2, W, 3, (0.3, 0.6, 1.0, 0.9))

    # Also check if dropping at the very bottom
    if getattr(comp, "drag_dest_index", -1) == len(comp.layers):
        _rect(sh, 0, get_row_y(H, len(comp.layers)) + rh - 2, W, 3, (0.3, 0.6, 1.0, 0.9))

    gpu.state.blend_set('NONE')

    fid = 0
    
    # --- BIG BOLD LIVE TIMECODE IN TOP LEFT ---
    fps = max(1.0, comp.fps)
    tc  = frames_to_timecode(max(0, scene.frame_current), fps)
    blf.size(fid, 18)  # Big size
    blf.color(fid, 0.9, 0.9, 0.9, 1.0)
    blf.position(fid, 16, H - int(RULER_H * 0.65), 0)
    blf.draw(fid, tc)

    blf.size(fid, 11)
    blf.enable(fid, blf.SHADOW)
    blf.shadow(fid, 3, 0, 0, 0, 1.0); blf.shadow_offset(fid, 1, -1)

    for i, layer in enumerate(comp.layers):
        y         = get_row_y(H, i)
        is_active = (i == comp.active_layer_index)
        r, g, b   = TYPE_COLORS.get(layer.layer_type, (0.3, 0.6, 1.0))
        text_y    = y + max(4, rh // 2 - 6)

        blf.color(fid, r, g, b, 1.0); blf.position(fid, 8, text_y, 0)
        blf.draw(fid, TYPE_ABBR.get(layer.layer_type, 'OB'))

        name = (layer.obj_name[:16] + "…") if len(layer.obj_name) > 17 else layer.obj_name
        blf.color(fid, 1.0, 1.0, 1.0, 1.0 if is_active else 0.72)
        blf.position(fid, 34, text_y, 0); blf.draw(fid, name)

        if layer.blend_mode != 'NORMAL':
            blf.color(fid, 0.55, 0.55, 0.55, 0.8)
            blf.position(fid, W - 60, text_y, 0); blf.draw(fid, layer.blend_mode[:3])

    blf.disable(fid, blf.SHADOW)
# ─────────────────────────────────────────────
#  DRAG LAYER (modal)
# ─────────────────────────────────────────────

class AE_OT_DragLayer(Operator):
    """Drag AE layer bars — middle to move, edges to trim"""
    bl_idname = "ae.drag_layer"; bl_label = "Drag AE Layer"
    _mode = None; _layer_idx = -1; _start_mx = 0; _orig_in = 0; _orig_out = 0

    def _hit(self, context, mx, my):
        comp = context.scene.ae_comp; region = context.region
        H = region.height; rh = _row_h()
        if my >= H - RULER_H:
            return None, None
        for i, layer in enumerate(comp.layers):
            y0 = get_row_y(H, i)
            if not (y0 <= my <= y0 + rh - 1):
                continue
            xi = frame_to_px(region, layer.layer_in)
            xo = frame_to_px(region, layer.layer_out)
            if abs(mx - xi) <= EDGE_PX: return i, 'TRIM_IN'
            if abs(mx - xo) <= EDGE_PX: return i, 'TRIM_OUT'
            if xi <= mx <= xo:          return i, 'MOVE'
            if mx < xi:                 return i, 'SELECT'
        return None, None

    def invoke(self, context, event):
        if context.region.type != 'WINDOW' or not _ae_overlay_active(context):
            return {'PASS_THROUGH'}
        idx, mode = self._hit(context, event.mouse_region_x, event.mouse_region_y)
        if idx is None:
            return {'PASS_THROUGH'}
        comp = context.scene.ae_comp; comp.active_layer_index = idx
        if mode == 'SELECT':
            obj = context.scene.objects.get(comp.layers[idx].obj_name)
            if obj:
                bpy.ops.object.select_all(action='DESELECT')
                obj.select_set(True); context.view_layer.objects.active = obj
            redraw_ae(context); return {'FINISHED'}
        layer = comp.layers[idx]
        if layer.locked:
            self.report({'WARNING'}, f"'{layer.obj_name}' is locked"); return {'CANCELLED'}
        self._mode = mode; self._layer_idx = idx
        self._start_mx = event.mouse_region_x
        self._orig_in = layer.layer_in; self._orig_out = layer.layer_out
        context.window.cursor_set('MOVE_X' if mode == 'MOVE' else 'SCROLL_X')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        comp = context.scene.ae_comp; region = context.region
        if event.type == 'MOUSEMOVE':
            if self._layer_idx < 0 or self._layer_idx >= len(comp.layers):
                return {'CANCELLED'}
            layer    = comp.layers[self._layer_idx]
            delta_px = event.mouse_region_x - self._start_mx
            f0       = px_to_frame(region, 0)
            f1       = px_to_frame(region, abs(delta_px))
            delta_f  = (f1 - f0) * (1 if delta_px >= 0 else -1)
            if self._mode == 'MOVE':
                dur = self._orig_out - self._orig_in
                ni  = max(0, self._orig_in + delta_f)
                layer.layer_in = ni; layer.layer_out = ni + dur
            elif self._mode == 'TRIM_IN':
                ni = max(0, self._orig_in + delta_f)
                if ni < layer.layer_out - 1: layer.layer_in = ni
            elif self._mode == 'TRIM_OUT':
                layer.layer_out = max(layer.layer_in + 1, self._orig_out + delta_f)
            ae_frame_change_handler(context.scene); redraw_ae(context)
            return {'RUNNING_MODAL'}
        elif event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            context.window.cursor_set('DEFAULT'); redraw_ae(context); return {'FINISHED'}
        elif event.type in {'RIGHTMOUSE', 'ESC'}:
            layer = comp.layers[self._layer_idx]
            layer.layer_in = self._orig_in; layer.layer_out = self._orig_out
            ae_frame_change_handler(context.scene)
            context.window.cursor_set('DEFAULT'); redraw_ae(context); return {'CANCELLED'}
        return {'RUNNING_MODAL'}


# ─────────────────────────────────────────────
#  SCRUB RULER (modal)
# ─────────────────────────────────────────────

class AE_OT_ScrubRuler(Operator):
    """Click / drag on the time ruler to scrub the playhead"""
    bl_idname = "ae.scrub_ruler"; bl_label = "Scrub Ruler"

    def _in_ruler(self, ctx, my):
        return my >= ctx.region.height - RULER_H

    def invoke(self, context, event):
        if context.region.type != 'WINDOW' or not _ae_overlay_active(context):
            return {'PASS_THROUGH'}
        if not self._in_ruler(context, event.mouse_region_y):
            return {'PASS_THROUGH'}
        self._scrub(context, event)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _scrub(self, context, event):
        f = px_to_frame(context.region, event.mouse_region_x)
        f = max(0, min(context.scene.frame_end, f))   # clamp ≥ 0 always
        context.scene.frame_current = f
        redraw_ae(context)

    def modal(self, context, event):
        if event.type == 'MOUSEMOVE':
            self._scrub(context, event); return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            return {'FINISHED'}
        if event.type in {'RIGHTMOUSE', 'ESC'}:
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}


# ─────────────────────────────────────────────
#  OPERATORS
# ─────────────────────────────────────────────

class AE_OT_NewComp(Operator):
    bl_idname = "ae.new_comp"; bl_label = "New Composition"
    bl_options = {'REGISTER', 'UNDO'}
    comp_name: StringProperty(name="Name",     default="Comp 1")
    width:     IntProperty(name="Width",        default=1920)
    height:    IntProperty(name="Height",       default=1080)
    fps:       FloatProperty(name="FPS",        default=30.0)
    duration:  IntProperty(name="Duration (f)", default=150)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        l = self.layout; l.use_property_split = True
        c = l.column(align=True)
        c.prop(self, "comp_name"); c.separator()
        c.prop(self, "width"); c.prop(self, "height"); c.separator()
        c.prop(self, "fps"); c.prop(self, "duration")

    def execute(self, context):
        s = context.scene; c = s.ae_comp
        c.comp_name = self.comp_name
        c.width = self.width; c.height = self.height
        c.fps = self.fps; c.duration = self.duration
        s.render.resolution_x = self.width; s.render.resolution_y = self.height
        s.render.fps = int(self.fps)
        s.frame_start = 0               # ALWAYS 0 in AE context
        s.frame_end   = self.duration - 1
        self.report({'INFO'}, f"'{self.comp_name}' {self.width}×{self.height} @ {self.fps}fps")
        return {'FINISHED'}


class AE_OT_AddLayer(Operator):
    bl_idname = "ae.add_layer"; bl_label = "Add as Layer"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene; comp = scene.ae_comp; added = 0
        for obj in context.selected_objects:
            if any(l.obj_name == obj.name for l in comp.layers):
                continue
            layer = comp.layers.add()
            layer.obj_name  = obj.name
            layer.layer_in  = max(0, scene.frame_current)
            layer.layer_out = scene.frame_end + 1
            tmap = {'FONT': 'TEXT', 'CURVE': 'SHAPE', 'CAMERA': 'CAMERA',
                    'LIGHT': 'LIGHT', 'EMPTY': 'NULL'}
            layer.layer_type = tmap.get(obj.type, 'OBJECT')
            r, g, b = TYPE_COLORS.get(layer.layer_type, (0.3, 0.7, 1.0))
            layer.label_color = (r, g, b); added += 1
        if added == 0:
            self.report({'WARNING'}, "No new objects selected")
        else:
            self.report({'INFO'}, f"Added {added} layer(s)")
            ae_frame_change_handler(scene); redraw_ae(context)
        return {'FINISHED'}


class AE_OT_AddNull(Operator):
    bl_idname = "ae.add_null"; bl_label = "Add Null"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        bpy.ops.object.empty_add(type='PLAIN_AXES')
        n = context.active_object; n.name = "Null"; n.empty_display_size = 0.1
        bpy.ops.ae.add_layer(); return {'FINISHED'}


class AE_OT_RemoveLayer(Operator):
    bl_idname = "ae.remove_layer"; bl_label = "Remove Layer"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            obj = context.scene.objects.get(comp.layers[idx].obj_name)
            if obj: obj.hide_viewport = obj.hide_render = False
            comp.layers.remove(idx)
            comp.active_layer_index = max(0, idx - 1)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_SetInPoint(Operator):
    bl_idname = "ae.set_in_point"; bl_label = "Set In  ["
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            layer = comp.layers[idx]; f = max(0, context.scene.frame_current)
            if f < layer.layer_out:
                layer.layer_in = f; ae_frame_change_handler(context.scene)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_SetOutPoint(Operator):
    bl_idname = "ae.set_out_point"; bl_label = "Set Out  ]"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            layer = comp.layers[idx]; f = max(0, context.scene.frame_current)
            if f > layer.layer_in:
                layer.layer_out = f; ae_frame_change_handler(context.scene)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_TrimToWork(Operator):
    bl_idname = "ae.trim_to_work"; bl_label = "Fill Work Area"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        s = context.scene; comp = s.ae_comp; idx = comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            l = comp.layers[idx]
            l.layer_in = max(0, s.frame_start); l.layer_out = s.frame_end + 1
            ae_frame_change_handler(s)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_SoloLayer(Operator):
    bl_idname = "ae.solo_layer"; bl_label = "Solo"
    bl_options = {'REGISTER', 'UNDO'}
    layer_index: IntProperty(default=-1)

    def execute(self, context):
        comp = context.scene.ae_comp
        idx  = self.layer_index if self.layer_index >= 0 else comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            comp.layers[idx].solo = not comp.layers[idx].solo
            ae_frame_change_handler(context.scene)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_MuteLayer(Operator):
    bl_idname = "ae.mute_layer"; bl_label = "Mute"
    bl_options = {'REGISTER', 'UNDO'}
    layer_index: IntProperty(default=-1)

    def execute(self, context):
        comp = context.scene.ae_comp
        idx  = self.layer_index if self.layer_index >= 0 else comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            comp.layers[idx].muted = not comp.layers[idx].muted
            ae_frame_change_handler(context.scene)
        redraw_ae(context); return {'FINISHED'}


class AE_OT_LockLayer(Operator):
    bl_idname = "ae.lock_layer"; bl_label = "Lock"
    bl_options = {'REGISTER', 'UNDO'}
    layer_index: IntProperty(default=-1)

    def execute(self, context):
        comp = context.scene.ae_comp
        idx  = self.layer_index if self.layer_index >= 0 else comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            comp.layers[idx].locked = not comp.layers[idx].locked
        redraw_ae(context); return {'FINISHED'}


class AE_OT_MoveLayerUp(Operator):
    bl_idname = "ae.move_layer_up"; bl_label = "Move Up"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if idx > 0:
            comp.layers.move(idx, idx-1); comp.active_layer_index = idx - 1
        redraw_ae(context); return {'FINISHED'}


class AE_OT_MoveLayerDown(Operator):
    bl_idname = "ae.move_layer_down"; bl_label = "Move Down"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if idx < len(comp.layers) - 1:
            comp.layers.move(idx, idx+1); comp.active_layer_index = idx + 1
        redraw_ae(context); return {'FINISHED'}


class AE_OT_SelectLayer(Operator):
    bl_idname = "ae.select_layer"; bl_label = "Select Layer"
    layer_index: IntProperty()

    def execute(self, context):
        comp = context.scene.ae_comp
        if 0 <= self.layer_index < len(comp.layers):
            comp.active_layer_index = self.layer_index
            obj = context.scene.objects.get(comp.layers[self.layer_index].obj_name)
            if obj:
                bpy.ops.object.select_all(action='DESELECT')
                obj.select_set(True); context.view_layer.objects.active = obj
        redraw_ae(context); return {'FINISHED'}


class AE_OT_SetParent(Operator):
    bl_idname = "ae.set_parent"; bl_label = "Apply Parent"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        comp = context.scene.ae_comp; idx = comp.active_layer_index
        if 0 <= idx < len(comp.layers):
            layer  = comp.layers[idx]
            child  = context.scene.objects.get(layer.obj_name)
            parent = context.scene.objects.get(layer.parent_name) if layer.parent_name else None
            if child:
                child.parent = parent
                self.report({'INFO'}, f"Parented → '{parent.name}'" if parent else "Parent cleared")
            else:
                self.report({'WARNING'}, "Object not found")
        return {'FINISHED'}


class AE_OT_ReorderLayer(Operator):
    """Drag to reorder layers in the CHANNELS region"""
    bl_idname = "ae.reorder_layer"
    bl_label = "Reorder AE Layer"

    _start_idx: IntProperty(default=-1)

    def invoke(self, context, event):
        if context.region.type != 'CHANNELS' or not _ae_overlay_active(context):
            return {'PASS_THROUGH'}

        comp = context.scene.ae_comp
        H = context.region.height
        rh = _row_h()
        my = event.mouse_region_y

        # Prevent dragging if clicking the top ruler/timecode area
        if my >= H - RULER_H:
            return {'PASS_THROUGH'}

        # Find which layer row was clicked
        for i in range(len(comp.layers)):
            y0 = get_row_y(H, i)
            if y0 <= my <= y0 + rh:
                self._start_idx = i
                comp.active_layer_index = i
                comp.drag_dest_index = i
                context.window_manager.modal_handler_add(self)
                context.window.cursor_set('HAND')
                return {'RUNNING_MODAL'}

        return {'PASS_THROUGH'}

    def modal(self, context, event):
        comp = context.scene.ae_comp
        H = context.region.height
        rh = _row_h()
        my = event.mouse_region_y

        if event.type == 'MOUSEMOVE':
            drop_idx = len(comp.layers)
            
            # Check if mouse is above the center of each row
            for i in range(len(comp.layers)):
                y0 = get_row_y(H, i)
                row_center = y0 + (rh // 2)
                if my > row_center:
                    drop_idx = i
                    break
            
            comp.drag_dest_index = drop_idx
            redraw_ae(context)
            return {'RUNNING_MODAL'}

        elif event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            dest = comp.drag_dest_index
            start = self._start_idx
            
            # If we dropped it in a new, valid position
            if dest >= 0 and dest != start and dest != start + 1:
                # If moving downwards, the target index shifts by 1 because the original item is removed first
                actual_dest = dest if dest < start else dest - 1
                
                comp.layers.move(start, actual_dest)
                comp.active_layer_index = actual_dest

            comp.drag_dest_index = -1
            context.window.cursor_set('DEFAULT')
            redraw_ae(context)
            return {'FINISHED'}

        elif event.type in {'RIGHTMOUSE', 'ESC'}:
            comp.drag_dest_index = -1
            context.window.cursor_set('DEFAULT')
            redraw_ae(context)
            return {'CANCELLED'}

        return {'RUNNING_MODAL'}
# ─────────────────────────────────────────────
#  UI LIST  (N-panel fallback)
# ─────────────────────────────────────────────

class AE_UL_LayerList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        f        = max(0, context.scene.frame_current)
        in_range = item.layer_in <= f < item.layer_out
        row      = layout.row(align=True)
        row.prop(item, "label_color", text="", emboss=True)
        op = row.operator("ae.select_layer", text=item.obj_name,
                          icon=TYPE_ICON.get(item.layer_type, 'OBJECT_DATA'), emboss=False)
        op.layer_index = index
        sub = row.row(); sub.enabled = False; sub.label(text="◆" if in_range else "◇")
        so = row.operator("ae.solo_layer", text="", icon='SOLO_ON' if item.solo else 'SOLO_OFF', emboss=item.solo)
        so.layer_index = index
        mu = row.operator("ae.mute_layer", text="", icon='HIDE_ON' if item.muted else 'HIDE_OFF', emboss=item.muted)
        mu.layer_index = index
        lk = row.operator("ae.lock_layer", text="", icon='LOCKED' if item.locked else 'UNLOCKED', emboss=item.locked)
        lk.layer_index = index


# ─────────────────────────────────────────────
#  N-PANELS
# ─────────────────────────────────────────────

class AE_PT_Sidebar(Panel):
    bl_label = "AE Motion"; bl_idname = "AE_PT_sidebar"
    bl_space_type = 'DOPESHEET_EDITOR'; bl_region_type = 'UI'; bl_category = "AE Motion"
    def draw(self, context): _draw_ae_panel(self.layout, context)


class AE_PT_View3DSidebar(Panel):
    bl_label = "AE Motion"; bl_idname = "AE_PT_view3d_sidebar"
    bl_space_type = 'VIEW_3D'; bl_region_type = 'UI'; bl_category = "AE Motion"
    def draw(self, context): _draw_ae_panel(self.layout, context)


def _draw_ae_panel(layout, context):
    scene = context.scene; comp = scene.ae_comp
    box = layout.box(); row = box.row(align=True)
    row.label(text=comp.comp_name, icon='SCENE_DATA')
    row.operator("ae.new_comp", text="", icon='ADD')
    box.label(text=f"{comp.width}×{comp.height}  {comp.fps:.0f}fps  {comp.duration}f")
    box.prop(comp, "show_ae_timeline", text="Enable AE Mode", toggle=True)
    layout.separator(factor=0.5)
    row = layout.row(align=True)
    row.operator("ae.add_layer", text="+ Layer", icon='OBJECT_DATA')
    row.operator("ae.add_null",  text="Null",    icon='EMPTY_AXIS')
    layout.template_list("AE_UL_LayerList", "", comp, "layers", comp, "active_layer_index", rows=6)
    row = layout.row(align=True)
    row.operator("ae.move_layer_up",   icon='TRIA_UP',   text="")
    row.operator("ae.move_layer_down", icon='TRIA_DOWN', text="")
    row.separator()
    row.operator("ae.remove_layer", icon='TRASH', text="")
    idx = comp.active_layer_index
    if not (0 <= idx < len(comp.layers)):
        return
    layer = comp.layers[idx]
    layout.separator(factor=0.5)
    box = layout.box(); box.label(text=layer.obj_name or "(no object)", icon='PROPERTIES')
    col = box.column(align=True)
    row = col.row(align=True); row.prop(layer, "layer_in", text="In"); row.prop(layer, "layer_out", text="Out")
    row = col.row(align=True)
    row.operator("ae.set_in_point", text="[ Set In"); row.operator("ae.set_out_point", text="Set Out ]")
    col.operator("ae.trim_to_work", text="Fill Work Area", icon='ARROW_LEFTRIGHT'); col.separator()
    row = col.row(align=True); row.prop(layer, "layer_type", text=""); row.prop(layer, "blend_mode", text="")
    col.prop(layer, "label_color", text="Color"); col.separator()
    row = col.row(align=True); row.prop(layer, "parent_name", text="Parent", icon='LINKED')
    row.operator("ae.set_parent", text="", icon='CHECKMARK'); col.separator()
    row = col.row(align=True)
    so = row.operator("ae.solo_layer", text="Solo", icon='SOLO_ON' if layer.solo else 'SOLO_OFF', emboss=layer.solo)
    so.layer_index = idx
    mu = row.operator("ae.mute_layer", text="Mute", icon='HIDE_ON' if layer.muted else 'HIDE_OFF', emboss=layer.muted)
    mu.layer_index = idx
    lk = row.operator("ae.lock_layer", text="Lock", icon='LOCKED' if layer.locked else 'UNLOCKED', emboss=layer.locked)
    lk.layer_index = idx


# ─────────────────────────────────────────────
#  KEYMAPS
# ─────────────────────────────────────────────

_keymap_items = []

def register_keymaps():
    wm = bpy.context.window_manager; kc = wm.keyconfigs.addon
    if kc is None: return
    
    # 1. General Dopesheet Keymap (For the main WINDOW area)
    km = kc.keymaps.new(name='Dopesheet', space_type='DOPESHEET_EDITOR')
    kmi  = km.keymap_items.new('ae.drag_layer',  type='LEFTMOUSE', value='PRESS')
    kmi2 = km.keymap_items.new('ae.scrub_ruler', type='LEFTMOUSE', value='PRESS')
    _keymap_items.extend([(km, kmi), (km, kmi2)])
    
    # 2. CHANNELS specific Keymap (Forces priority over native Blender row-selection)
    km_chan = kc.keymaps.new(name='Animation Channels', space_type='DOPESHEET_EDITOR', region_type='CHANNELS')
    kmi3 = km_chan.keymap_items.new('ae.reorder_layer', type='LEFTMOUSE', value='PRESS')
    _keymap_items.append((km_chan, kmi3))

def unregister_keymaps():
    for km, kmi in _keymap_items:
        try: km.keymap_items.remove(kmi)
        except Exception: pass
    _keymap_items.clear()


# ─────────────────────────────────────────────
#  REGISTER / UNREGISTER
# ─────────────────────────────────────────────

classes = [
    AE_LayerItem, AE_CompSettings,
    AE_UL_LayerList,
    AE_OT_DragLayer, AE_OT_ScrubRuler,AE_OT_ReorderLayer,
    AE_OT_NewComp, AE_OT_AddLayer, AE_OT_AddNull, AE_OT_RemoveLayer,
    AE_OT_SetInPoint, AE_OT_SetOutPoint, AE_OT_TrimToWork,
    AE_OT_SoloLayer, AE_OT_MuteLayer, AE_OT_LockLayer,
    AE_OT_MoveLayerUp, AE_OT_MoveLayerDown, AE_OT_SelectLayer,
    AE_OT_SetParent,
    AE_PT_Sidebar, AE_PT_View3DSidebar,
    # AE_HT_DopesheetHeader is intentionally absent — replaced by monkey-patch.
]


def register():
    global _draw_handle_window, _draw_handle_channels, _draw_handle_header
    global _original_header_draw

    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.ae_comp = bpy.props.PointerProperty(type=AE_CompSettings)

    if ae_frame_change_handler not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(ae_frame_change_handler)

    # HEADER POST_PIXEL — dark background behind our buttons
    _draw_handle_header = bpy.types.SpaceDopeSheetEditor.draw_handler_add(
        draw_ae_header_bg, (), 'HEADER', 'POST_PIXEL'
    )
    # WINDOW POST_PIXEL — timeline bars + ruler
    _draw_handle_window = bpy.types.SpaceDopeSheetEditor.draw_handler_add(
        draw_ae_bars, (), 'WINDOW', 'POST_PIXEL'
    )
    # CHANNELS POST_PIXEL — layer label strip
    _draw_handle_channels = bpy.types.SpaceDopeSheetEditor.draw_handler_add(
        draw_ae_labels, (), 'CHANNELS', 'POST_PIXEL'
    )

    # Monkey-patch the native Dopesheet header:
    #   AE OFF → original + our "AE" toggle appended
    #   AE ON  → ONLY our custom header (no Dopesheet chrome at all)
    _original_header_draw = bpy.types.DOPESHEET_HT_header.draw
    bpy.types.DOPESHEET_HT_header.draw = _ae_patched_header_draw

    register_keymaps()
    print("[AE Motion Design v4.3] Registered.")
    print("  → Open a Dope Sheet area and click 'AE' in its header to enter AE mode.")


def unregister():
    global _draw_handle_window, _draw_handle_channels, _draw_handle_header
    global _original_header_draw

    unregister_keymaps()

    # Restore original header before anything else
    if _original_header_draw is not None:
        bpy.types.DOPESHEET_HT_header.draw = _original_header_draw
        _original_header_draw = None

    if ae_frame_change_handler in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(ae_frame_change_handler)

    for handle, region in [
        (_draw_handle_header,   'HEADER'),
        (_draw_handle_window,   'WINDOW'),
        (_draw_handle_channels, 'CHANNELS'),
    ]:
        if handle is not None:
            try:
                bpy.types.SpaceDopeSheetEditor.draw_handler_remove(handle, region)
            except Exception:
                pass

    _draw_handle_header = _draw_handle_window = _draw_handle_channels = None

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    if hasattr(bpy.types.Scene, 'ae_comp'):
        del bpy.types.Scene.ae_comp

    print("[AE Motion Design v4.3] Unregistered.")


if __name__ == "__main__":
    register()