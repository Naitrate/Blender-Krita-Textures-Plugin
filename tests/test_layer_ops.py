"""Integration tests for layer extraction and the drop/reference operators.

    blender --background --factory-startup --python tests/test_layer_ops.py

Uses a real multi-layer Krita template (copied to a temp dir so it can be
mutated) rather than a synthetic document, because nothing here can author
Krita's tile format.
"""

import os
import shutil
import subprocess
import sys
import time
import zipfile

import addon_utils
import bpy

PKG = "bl_ext.user_default.kra_textures"
TEMPLATES = (
    "/home/Bryce/.local/share/Steam/steamapps/common/Krita/krita.appdir"
    "/usr/share/krita/templates"
)
DOC = "Anim-Jp-EN.kra"

_results = []


def check(label, got, want):
    ok = got == want
    _results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
          + ("" if ok else f": got {got!r}, want {want!r}"))


def note(label, value):
    print(f"        {label}: {value}")


def find_doc():
    out = subprocess.run(
        ["find", TEMPLATES, "-iname", DOC], capture_output=True, text=True
    ).stdout.split()
    return out[0] if out else None


def drop_layer_from_maindoc(src, dst, layer_name):
    """Rewrite a .kra with one <layer> element removed from maindoc.xml."""
    with zipfile.ZipFile(src) as zin:
        items = [(i, zin.read(i.filename)) for i in zin.infolist()]
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info, data in items:
            if info.filename == "maindoc.xml":
                text = data.decode("utf-8")
                needle = f'name="{layer_name}"'
                start = text.find(needle)
                if start != -1:
                    open_tag = text.rfind("<layer", 0, start)
                    close = text.find("/>", start)
                    if open_tag != -1 and close != -1:
                        text = text[:open_tag] + text[close + 2:]
                data = text.encode("utf-8")
            zout.writestr(info.filename, data)


def main():
    mod = addon_utils.enable(PKG, default_set=True, persistent=False)
    if mod is None:
        print("FATAL: could not enable", PKG)
        sys.exit(1)
    sync, kra = mod.sync, mod.kra

    src = find_doc()
    if src is None:
        print("FATAL: template not found:", DOC)
        sys.exit(1)

    import tempfile
    tmp = tempfile.mkdtemp(prefix="kra_layerops_")
    doc = os.path.join(tmp, "character_basecolor.kra")
    shutil.copy2(src, doc)

    print("--- catalog ---")
    entry = sync.layer_catalog(doc)
    flat = kra.flatten_tree(entry["tree"])
    names = [n["name"] for n in flat]
    note("canvas", entry["size"])
    note("layers", len(names))
    check("catalog reports layers", len(names) > 10, True)
    check("topmost layer first (matches Krita's docker)",
          names[0], "Color Set")
    check("group nesting captured",
          any(n["depth"] > 0 for n in flat), True)
    check("groups expose children",
          any(n["children"] for n in entry["tree"]), True)

    print("\n--- load a single paint layer ---")
    paint = next(
        n for n in flat
        if n["nodetype"] == "paintlayer" and n["name"] == "Background"
    )
    t0 = time.perf_counter()
    limg = sync.load_layer(doc, paint)
    note("decode time", f"{time.perf_counter() - t0:.2f}s")
    check("layer image created", limg is not None, True)
    check("layer image is canvas-sized", tuple(limg.size), entry["size"])
    check("tracked as a layer", bool(limg.get("kra_layer")), True)
    check("layer name recorded", limg["kra_layer_name"], "Background")
    check("kind recorded", limg["kra_layer_kind"], "paintlayer")
    check("content hash recorded", bool(limg.get("kra_layer_hash")), True)
    check("cache file exists", os.path.exists(sync.image_cache_path(limg)), True)

    print("\n--- composite and layer caches are distinct ---")
    cimg = sync.load(doc)
    check("separate datablocks", cimg.name != limg.name, True)
    check("separate cache files",
          sync.image_cache_path(cimg) != sync.image_cache_path(limg), True)

    print("\n--- load a group layer (flattened) ---")
    group = next(n for n in entry["tree"] if n["children"] and n["visible"])
    note("group", f"{group['name']!r} with {len(group['children'])} children")
    gimg = sync.load_layer(doc, group)
    check("group image created", gimg is not None, True)
    check("group image is canvas-sized", tuple(gimg.size), entry["size"])
    check("group kind recorded", gimg["kra_layer_kind"], "group")

    print("\n--- reuse rather than duplicate ---")
    before = len(bpy.data.images)
    again = sync.load_layer(doc, paint)
    check("no duplicate datablock", len(bpy.data.images), before)
    check("same datablock returned", again == limg, True)

    print("\n--- touch file: sig advances, pixels not re-decoded ---")
    stored_hash = limg["kra_layer_hash"]
    sig_before = limg["kra_sig"]
    time.sleep(0.01)
    os.utime(doc, None)
    t0 = time.perf_counter()
    changed, msg = sync.refresh(limg)
    elapsed = time.perf_counter() - t0
    note("refresh time after touch", f"{elapsed:.3f}s")
    check("reports no pixel change", changed, False)
    check("no error", msg, None)
    check("signature advanced", limg["kra_sig"] != sig_before, True)
    check("content hash unchanged", limg["kra_layer_hash"], stored_hash)
    check("skipped the expensive decode (under 0.25s)", elapsed < 0.25, True)

    print("\n--- layer deleted from the document ---")
    gone_doc = os.path.join(tmp, "gone.kra")
    drop_layer_from_maindoc(doc, gone_doc, "Background")
    gimg2 = sync.load_layer(gone_doc, paint)
    check("loaded before removal", gimg2 is not None, True)
    stripped = os.path.join(tmp, "gone2.kra")
    drop_layer_from_maindoc(doc, stripped, "Background")
    shutil.copy2(stripped, gone_doc)
    os.utime(gone_doc, None)
    changed, msg = sync.refresh(gimg2, force=True)
    check("missing layer reported", bool(msg), True)
    check("error mentions the layer", "no longer exists" in (msg or ""), True)
    check("error flag set on datablock", bool(gimg2.get("kra_error")), True)

    print("\n--- layers with no pixel data are refused ---")
    novec = next((n for n in flat if n["nodetype"] in
                  {"shapelayer", "clonelayer"} and not n["children"]), None)
    if novec is None:
        note("skipped", "no vector/clone layer in this template")
    else:
        try:
            sync.load_layer(doc, novec)
            check(f"{novec['nodetype']} refused", False, True)
        except (kra.KraError, mod.layers.LayerError):
            check(f"{novec['nodetype']} refused", True, True)

    print("\n--- re-drop onto the same material (reported bug) ---")
    bpy.ops.mesh.primitive_cube_add()
    cube = bpy.context.active_object
    mat = bpy.data.materials.new("DropMat")
    mat.use_nodes = True
    cube.data.materials.append(mat)

    res = bpy.ops.kra.load(
        filepath=doc, directory=tmp,
        files=[{"name": os.path.basename(doc)}], attach_node=True,
    )
    check("first drop finished", "FINISHED" in res, True)
    n1 = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    check("one texture node after first drop", len(n1), 1)

    res = bpy.ops.kra.load(
        filepath=doc, directory=tmp,
        files=[{"name": os.path.basename(doc)}], attach_node=True,
    )
    check("second drop finished", "FINISHED" in res, True)
    n2 = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    check("no duplicate node on re-drop", len(n2), 1)
    check("existing node made active",
          mat.node_tree.nodes.active.type, "TEX_IMAGE")

    print("\n--- drop onto an object with no material ---")
    bpy.ops.mesh.primitive_cone_add()
    cone = bpy.context.active_object
    check("cone starts with no material", len(cone.data.materials), 0)
    other = os.path.join(tmp, "second_basecolor.kra")
    shutil.copy2(src, other)
    bpy.ops.kra.load(
        filepath=other, directory=tmp,
        files=[{"name": "second_basecolor.kra"}], attach_node=True,
    )
    check("material created automatically", len(cone.data.materials), 1)
    if cone.active_material:
        tex = [n for n in cone.active_material.node_tree.nodes
               if n.type == "TEX_IMAGE"]
        check("texture node added to new material", len(tex), 1)

    print("\n--- reference image empty (reported bug) ---")
    ref = os.path.join(tmp, "ref_basecolor.kra")
    shutil.copy2(src, ref)
    res = bpy.ops.kra.add_reference(
        filepath=ref, directory=tmp, files=[{"name": "ref_basecolor.kra"}],
        align_to_view=False,
    )
    check("add_reference finished", "FINISHED" in res, True)
    empties = [o for o in bpy.data.objects
               if o.type == "EMPTY" and o.empty_display_type == "IMAGE"]
    check("image empty created", len(empties) >= 1, True)
    if empties:
        e = empties[-1]
        check("empty carries the image", e.data is not None, True)
        check("image is .kra-backed", bool(e.data.get("kra_path")), True)
        check("filter shows .kra",
              "*.kra" in bpy.ops.kra.add_reference.get_rna_type()
              .properties["filter_glob"].default, True)

    print("\n--- rescan picks up catalog changes ---")
    res = bpy.ops.kra.refresh_catalog(kra_path=doc)
    check("rescan runs", "FINISHED" in res, True)
    check("catalog cached after rescan",
          sync.catalog_if_known(doc) is not None, True)
    sync.forget_catalog(doc)
    check("forget clears it", sync.catalog_if_known(doc), None)

    print("\n--- load all groups ---")
    for img in list(bpy.data.images):
        if img.get("kra_layer"):
            bpy.data.images.remove(img)
    res = bpy.ops.kra.load_all_layers(kra_path=doc, groups_only=True)
    loaded = [i for i in bpy.data.images if i.get("kra_layer")]
    note("group images loaded", len(loaded))
    check("groups_only loaded something", len(loaded) >= 1, True)
    check("all are canvas-sized",
          all(tuple(i.size) == entry["size"] for i in loaded), True)

    total, passed = len(_results), sum(_results)
    print(f"\n{'=' * 52}\n{passed}/{total} checks passed\n{'=' * 52}")
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
