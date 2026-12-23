"""Headless integration test.

Run with:
    blender --background --factory-startup --python tests/test_integration.py

Builds synthetic .kra archives from real Krita template parts, then exercises
load, change-detection, reload, and the error paths inside a live Blender.
"""

import os
import subprocess
import sys
import tempfile
import time
import zipfile

import addon_utils
import bpy

PKG = "bl_ext.user_default.kra_textures"
TEMPLATES = (
    "/home/Bryce/.local/share/Steam/steamapps/common/Krita/krita.appdir"
    "/usr/share/krita/templates"
)

_results = []


def check(label, got, want):
    ok = got == want
    _results.append(ok)
    status = "PASS" if ok else "FAIL"
    detail = f"{got!r}" if ok else f"got {got!r}, want {want!r}"
    print(f"  [{status}] {label}: {detail}")
    return ok


def find_template(name):
    out = subprocess.run(
        ["find", TEMPLATES, "-iname", name], capture_output=True, text=True
    ).stdout.split()
    return out[0] if out else None


def merged_bytes(kra_path):
    with zipfile.ZipFile(kra_path) as zf:
        return zf.read("mergedimage.png")


MAINDOC = """<?xml version="1.0" encoding="UTF-8"?>
<DOC xmlns="http://www.calligra.org/DTD/krita" syntaxVersion="2" editor="Krita">
 <IMAGE width="{w}" height="{h}" name="test" colorspacename="RGBA"
        profile="sRGB built-in" mime="application/x-kra" x-res="100" y-res="100">
  <layers>
   <layer name="Layer 1" nodetype="paintlayer" filename="layer2" opacity="255"
          visible="1" x="0" y="0"/>
  </layers>
 </IMAGE>
</DOC>
"""


def write_kra(path, merged, w, h, include_merged=True):
    """Assemble a minimal but structurally real .kra."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/x-kra")
        zf.writestr("maindoc.xml", MAINDOC.format(w=w, h=h))
        zf.writestr("preview.png", merged[:512])
        if include_merged:
            zf.writestr("mergedimage.png", merged)


def main():
    print("Blender", bpy.app.version_string)

    mod = addon_utils.enable(PKG, default_set=True, persistent=False)
    if mod is None:
        print("FATAL: could not enable", PKG)
        sys.exit(1)
    print("enabled", PKG, "\n")

    sync, kra = mod.sync, mod.kra

    small = find_template("Texture512x5128bitsrgb.kra")
    big = find_template("Texture2048x20488bitsrgb.kra")
    assert small and big, "Krita templates not found"
    small_png, big_png = merged_bytes(small), merged_bytes(big)

    tmp = tempfile.mkdtemp(prefix="kra_test_")
    doc = os.path.join(tmp, "wood_basecolor.kra")

    print("--- registration ---")
    check("load operator", hasattr(bpy.ops.kra, "load"), True)
    check("reload operator", hasattr(bpy.ops.kra, "reload"), True)
    check("file handler", "KRA_FH_import" in dir(bpy.types), True)
    check("prefs reachable", sync.prefs() is not None, True)

    print("\n--- initial load ---")
    write_kra(doc, small_png, 512, 512)
    img = sync.load(doc)
    check("datablock name", img.name, "wood_basecolor.kra")
    check("resolution", tuple(img.size), (512, 512))
    check("colorspace (basecolor -> sRGB)", img.colorspace_settings.name, "sRGB")
    check("alpha mode", img.alpha_mode, "STRAIGHT")
    check("tracked", sync.is_tracked(img), True)
    check("kra_path recorded", img["kra_path"], os.path.abspath(doc))
    check("cache file exists", os.path.exists(sync.cache_path(doc)), True)
    check("filepath points at cache", bpy.path.abspath(img.filepath),
          sync.cache_path(doc))

    print("\n--- no-op tick (file unchanged) ---")
    changed, _ = sync.refresh(img)
    check("unchanged file does not reload", changed, False)

    print("\n--- simulated Krita save (512 -> 2048) ---")
    time.sleep(0.01)
    write_kra(doc, big_png, 2048, 2048)
    changed, msg = sync.refresh(img)
    check("change detected", changed, True)
    check("no error", msg, None)
    check("resolution updated", tuple(img.size), (2048, 2048))

    print("\n--- timer tick path ---")
    time.sleep(0.01)
    write_kra(doc, small_png, 512, 512)
    interval = sync._tick()
    check("tick returns interval", isinstance(interval, float), True)
    check("tick reloaded image", tuple(img.size), (512, 512))

    print("\n--- per-image opt-out ---")
    img["kra_auto"] = 0
    time.sleep(0.01)
    write_kra(doc, big_png, 2048, 2048)
    sync._tick()
    check("paused image not reloaded", tuple(img.size), (512, 512))
    img["kra_auto"] = 1
    sync._tick()
    check("resuming picks up change", tuple(img.size), (2048, 2048))

    print("\n--- global auto-reload off ---")
    p = sync.prefs()
    p.auto_reload = False
    time.sleep(0.01)
    write_kra(doc, small_png, 512, 512)
    sync._tick()
    check("global off suppresses reload", tuple(img.size), (2048, 2048))
    p.auto_reload = True
    sync._tick()
    check("global on resumes", tuple(img.size), (512, 512))

    print("\n--- reuse: loading same path twice ---")
    before = len(bpy.data.images)
    img2 = sync.load(doc)
    check("no duplicate datablock", len(bpy.data.images), before)
    check("same datablock returned", img2 == img, True)

    print("\n--- mid-save (truncated archive) is retryable ---")
    good = open(doc, "rb").read()
    time.sleep(0.01)
    with open(doc, "wb") as fh:
        fh.write(good[: len(good) // 2])
    sig_before = img.get("kra_sig")
    changed, msg = sync.refresh(img)
    check("truncated: no reload", changed, False)
    check("truncated: reported as no error", msg, None)
    check("truncated: signature untouched (will retry)",
          img.get("kra_sig"), sig_before)
    check("truncated: no error flag set", img.get("kra_error"), None)
    with open(doc, "wb") as fh:  # restore
        fh.write(good)

    print("\n--- missing mergedimage is a hard error ---")
    nomerge = os.path.join(tmp, "nomerge.kra")
    write_kra(nomerge, small_png, 512, 512, include_merged=False)
    try:
        sync.load(nomerge)
        check("raises KraError", False, True)
    except kra.KraError as exc:
        check("raises KraError", True, True)
        check("message mentions saving in Krita", "save" in str(exc).lower(), True)
    check("no datablock leaked on failure",
          any(i.name == "nomerge.kra" for i in bpy.data.images), False)

    print("\n--- deleted source file ---")
    gone = os.path.join(tmp, "gone.kra")
    write_kra(gone, small_png, 512, 512)
    gimg = sync.load(gone)
    os.unlink(gone)
    changed, msg = sync.refresh(gimg)
    check("missing file: no reload", changed, False)
    check("missing file: error surfaced", bool(msg), True)
    check("missing file: flag on datablock", bool(gimg.get("kra_error")), True)
    check("missing file: does not crash tick", isinstance(sync._tick(), float), True)

    print("\n--- cache recovery (load_post handler) ---")
    cpath = sync.cache_path(doc)
    os.unlink(cpath)
    check("cache removed", os.path.exists(cpath), False)
    sync._on_load_post(None)
    check("handler re-extracted cache", os.path.exists(cpath), True)

    print("\n--- colorspace auto-detection on load ---")
    rough = os.path.join(tmp, "wood_roughness.kra")
    write_kra(rough, small_png, 512, 512)
    rimg = sync.load(rough)
    check("roughness -> Non-Color", rimg.colorspace_settings.name, "Non-Color")

    print("\n--- explicit colorspace override ---")
    ov = os.path.join(tmp, "wood_roughness2.kra")
    write_kra(ov, small_png, 512, 512)
    oimg = sync.load(ov, colorspace="sRGB")
    check("override respected", oimg.colorspace_settings.name, "sRGB")

    print("\n--- operators ---")
    res = bpy.ops.kra.reload_all()
    check("reload_all runs", "FINISHED" in res, True)
    res = bpy.ops.kra.reload(image_name=img.name)
    check("reload(image_name) runs", "FINISHED" in res, True)
    res = bpy.ops.kra.untrack(image_name=rimg.name)
    check("untrack runs", "FINISHED" in res, True)
    check("untrack clears tracking", sync.is_tracked(rimg), False)
    check("untrack keeps pixels", tuple(rimg.size), (512, 512))

    print("\n--- node attachment ---")
    bpy.ops.mesh.primitive_cube_add()
    obj = bpy.context.active_object
    mat = bpy.data.materials.new("M")
    mat.use_nodes = True
    obj.data.materials.append(mat)
    node_kra = os.path.join(tmp, "attach_basecolor.kra")
    write_kra(node_kra, small_png, 512, 512)
    res = bpy.ops.kra.load(
        filepath=node_kra, directory=tmp,
        files=[{"name": "attach_basecolor.kra"}], attach_node=True,
    )
    check("load operator FINISHED", "FINISHED" in res, True)
    tex = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    check("image texture node added", len(tex), 1)
    if tex:
        check("node bound to image", tex[0].image.name, "attach_basecolor.kra")
        bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        check("wired to Base Color", bsdf.inputs["Base Color"].is_linked, True)

    print("\n--- autosave sibling is skipped ---")
    auto = os.path.join(tmp, "thing-autosave.kra")
    write_kra(auto, small_png, 512, 512)
    # bpy.ops raises RuntimeError when an operator reports {'ERROR'}, so a
    # refusal surfaces as an exception rather than a CANCELLED return.
    try:
        bpy.ops.kra.load(
            filepath=auto, directory=tmp, files=[{"name": "thing-autosave.kra"}]
        )
        check("autosave refused", False, True)
    except RuntimeError:
        check("autosave refused", True, True)
    check("no autosave datablock created",
          any(i.name == "thing-autosave.kra" for i in bpy.data.images), False)

    print("\n--- unregister cleanly ---")
    addon_utils.disable(PKG, default_set=False)
    check("timer removed", bpy.app.timers.is_registered(sync._tick), False)
    check("handler removed", sync._on_load_post in bpy.app.handlers.load_post, False)

    total, passed = len(_results), sum(_results)
    print(f"\n{'=' * 46}\n{passed}/{total} checks passed\n{'=' * 46}")
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
