"""Exercise panel draw() in a real GUI Blender.

Headless (--background) never builds regions, so draw callbacks never run and
a typo in a layout path or icon name goes unnoticed until a user opens the
tab. This drives an actual GUI instance on a virtual display.

    Xvfb :99 -screen 0 1600x1000x24 &
    DISPLAY=:99 blender --factory-startup --python tests/test_ui_draw.py

A sidebar tab cannot be activated from script (Region.active_panel_category
is read-only), so the draw functions are invoked through popup_menu, which
hands them a real UILayout — the same object the sidebar would pass.
"""

import os
import struct
import sys
import tempfile
import traceback
import zipfile
import zlib

import addon_utils
import bpy

PKG = "bl_ext.user_default.kra_textures"

MAINDOC = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<DOC xmlns="http://www.calligra.org/DTD/krita" syntaxVersion="2">'
    '<IMAGE width="64" height="64" name="t" colorspacename="RGBA">'
    '<layers><layer name="L" filename="layer2"/></layers></IMAGE></DOC>'
)

_failures = []
_drawn = []


def png_bytes(w=64, h=64, rgba=(200, 120, 60, 255)):
    raw = b"".join(b"\x00" + bytes(rgba) * w for _ in range(h))

    def chunk(tag, data):
        body = tag + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_kra(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/x-kra")
        zf.writestr("maindoc.xml", MAINDOC)
        zf.writestr("mergedimage.png", png_bytes())


class Shim:
    """Stands in for a Panel instance; draw() only touches self.layout."""

    def __init__(self, layout):
        self.layout = layout


def draw_via_popup(label, fn):
    """Run ``fn(layout, context)`` against a real UILayout."""

    def cb(popup, context):
        try:
            fn(popup.layout, context)
            _drawn.append(label)
        except Exception:
            _failures.append((label, traceback.format_exc()))

    try:
        bpy.context.window_manager.popup_menu(cb, title=label)
    except Exception:
        _failures.append((label + " (popup)", traceback.format_exc()))


def main():
    mod = addon_utils.enable(PKG, default_set=True, persistent=False)
    if mod is None:
        print("DRAW_FATAL could not enable addon")
        sys.exit(1)
    sync, ui = mod.sync, mod.ui

    tmp = tempfile.mkdtemp(prefix="kra_ui_")

    # Healthy image.
    good = os.path.join(tmp, "wood_basecolor.kra")
    make_kra(good)
    img = sync.load(good)
    print("DRAW_IMAGE_SIZE", tuple(img.size))

    # Image whose source vanished, so the error branch draws.
    broken = os.path.join(tmp, "broken_roughness.kra")
    make_kra(broken)
    bimg = sync.load(broken)
    os.unlink(broken)
    sync.refresh(bimg)
    print("DRAW_ERRFLAG", bool(bimg.get("kra_error")))

    # Image missing kra_auto, exercising the guard in _draw_auto_toggle.
    bare = os.path.join(tmp, "bare.kra")
    make_kra(bare)
    cimg = sync.load(bare)
    del cimg["kra_auto"]
    print("DRAW_BARE_NO_AUTO", "kra_auto" not in cimg)

    ctx = bpy.context

    # Main sidebar body, shared by the 3D view and node editor panels.
    draw_via_popup("sidebar_body", lambda lay, c: ui._draw_body(lay, c))

    # Guard must have repaired the missing property during that draw.
    print("DRAW_GUARD_REPAIRED", cimg.get("kra_auto"))

    # Expand a real multi-layer document so the layer list, nesting indents,
    # per-kind icons and load buttons all actually draw.
    import shutil
    import subprocess
    tpl = subprocess.run(
        ["find",
         "/home/Bryce/.local/share/Steam/steamapps/common/Krita/krita.appdir"
         "/usr/share/krita/templates", "-iname", "Anim-Jp-EN.kra"],
        capture_output=True, text=True,
    ).stdout.split()
    if tpl:
        real = os.path.join(tmp, "multilayer_basecolor.kra")
        shutil.copy2(tpl[0], real)
        rimg = sync.load(real)
        entry = sync.layer_catalog(real)
        flat = mod.kra.flatten_tree(entry["tree"])
        print("DRAW_CATALOG_LAYERS", len(flat))
        # One extracted layer, so loaded/unloaded rows both render.
        paint = next(
            (n for n in flat
             if n["nodetype"] == "paintlayer" and n["filename"]
             and n["name"] == "Background"),
            None,
        )
        if paint:
            sync.load_layer(real, paint)
        ui._expanded.add(os.path.abspath(real))
        print("DRAW_EXPANDED", os.path.abspath(real) in ui._expanded)
    else:
        print("DRAW_CATALOG_LAYERS skipped-no-template")

    # AddonPreferences.draw is not covered here: it calls layout.prop(self, ...)
    # which needs a genuine bpy_struct for self, and AddonPreferences.layout is
    # assigned by the UI and cannot be set from script. It is exercised by
    # opening Preferences -> Add-ons manually.

    # Image Editor panel, with a real image-editor space in context.
    target = None
    for area in ctx.screen.areas:
        if area.type in {"PROPERTIES", "OUTLINER"}:
            area.type = "IMAGE_EDITOR"
            target = area
            break
    if target is not None:
        space = target.spaces[0]
        space.image = img
        with ctx.temp_override(area=target, space_data=space):
            print("DRAW_IMG_PANEL_POLL",
                  ui.KRA_PT_image_editor.poll(bpy.context))
            draw_via_popup(
                "image_editor_panel",
                lambda lay, c: ui.KRA_PT_image_editor.draw(Shim(lay), c),
            )
    else:
        print("DRAW_IMG_PANEL_POLL skipped-no-area")

    # Node editor panel poll, with a shader tree in context.
    bpy.ops.mesh.primitive_cube_add()
    mat = bpy.data.materials.new("M")
    mat.use_nodes = True
    bpy.context.active_object.data.materials.append(mat)

    def finish():
        print("DRAW_OK", sorted(set(_drawn)))
        for label, tb in _failures:
            print(f"DRAW_FAIL {label}\n{tb}")
        print("DRAW_FAILCOUNT", len(_failures))
        print("DRAW_DONE")
        bpy.ops.wm.quit_blender()

    bpy.app.timers.register(finish, first_interval=3.0)


if __name__ == "__main__":
    main()
