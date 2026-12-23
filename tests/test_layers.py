"""Verify the layer decoder against ground truth.

Run inside Blender, which supplies numpy and a PNG reader:

    blender --background --factory-startup --python tests/test_layers.py

Three things are being proven:

1. LZF is implemented correctly. Every tile must decompress to exactly
   tile_w * tile_h * pixel_size bytes. Across thousands of tiles an
   incorrect decompressor cannot keep hitting the exact size.

2. The whole pipeline agrees with Krita: decoding every visible paint layer
   of a real document and alpha-compositing them must reproduce Krita's own
   mergedimage.png. This pins planarity, tile placement, clipping, default
   pixels and the alpha plane.

3. 8-bit RGBA samples are ordered BGRA. The bundled templates are greyscale,
   so they cannot distinguish red from blue; part E settles it against a
   deliberately colorful document that Krita itself authored. All 24 channel
   permutations are scored rather than any order being assumed.
"""

import itertools
import os
import subprocess
import sys
import tempfile
import zipfile

import bpy
import numpy as np

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
from kra_textures import kra, lzf  # noqa: E402
from kra_textures import layers as klayers  # noqa: E402

TEMPLATES = (
    "/home/Bryce/.local/share/Steam/steamapps/common/Krita/krita.appdir"
    "/usr/share/krita/templates"
)
# RGBA document whose visible layers are all normal-blend paint layers, so a
# plain alpha-over composite must reproduce its mergedimage.png.
COMPOSITE_DOC = "Anim-Jp-EN.kra"

# Written by tools/make_ground_truth.sh: Krita converting a known PNG, giving
# a single-layer document with saturated primaries.
COLOR_KRA = os.environ.get("KRA_COLOR_DOC", "")
COLOR_PNG = os.environ.get("KRA_COLOR_PNG", "")

_results = []


def check(label, got, want):
    ok = got == want
    _results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
          + ("" if ok else f": got {got!r}, want {want!r}"))


def note(label, value):
    print(f"        {label}: {value}")


def all_templates():
    return sorted(
        subprocess.run(
            ["find", TEMPLATES, "-iname", "*.kra"], capture_output=True, text=True
        ).stdout.split()
    )


def load_png_rgba(path):
    """Read a PNG into a top-down uint8 array via Blender."""
    img = bpy.data.images.load(path, check_existing=False)
    # Non-Color guarantees .pixels is the raw buffer with no transform.
    img.colorspace_settings.name = "Non-Color"
    w, h = img.size
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    arr = (buf.reshape(h, w, 4) * 255.0 + 0.5).astype(np.uint8)
    bpy.data.images.remove(img)
    # Blender stores images bottom-up.
    return arr[::-1]


def part_a_structural():
    print("--- A. LZF structural validation over every template layer ---")
    total_tiles = total_bytes = docs = 0
    failures = []
    pixel_sizes = {}

    for path in all_templates():
        try:
            doc, tree = kra.layer_tree(path)
        except kra.KraError:
            continue
        flat = kra.flatten_tree(tree)
        touched = False
        for node in flat:
            if not node["filename"]:
                continue
            try:
                blob = kra.read_layer_data(path, doc, node["filename"])
            except kra.KraError:
                continue
            try:
                info, _ = klayers.parse_header(blob)
            except klayers.LayerError as exc:
                failures.append(f"{os.path.basename(path)}/{node['name']}: {exc}")
                continue
            if info["tile_count"] == 0:
                continue
            ps = info["pixel_size"]
            pixel_sizes[ps] = pixel_sizes.get(ps, 0) + 1
            expected = info["tile_w"] * info["tile_h"] * ps
            try:
                for _x, _y, tile in klayers.iter_tiles(blob):
                    if len(tile) != expected:
                        raise klayers.LayerError(
                            f"tile is {len(tile)}, expected {expected}"
                        )
                    total_tiles += 1
                    total_bytes += len(tile)
                touched = True
            except (klayers.LayerError, lzf.LzfError) as exc:
                failures.append(f"{os.path.basename(path)}/{node['name']}: {exc}")
        if touched:
            docs += 1

    note("documents with layer data", docs)
    note("tiles decompressed", total_tiles)
    note("bytes produced", f"{total_bytes / 1e6:.1f} MB")
    note("pixel sizes seen", {klayers.describe_pixel_size(k): v
                              for k, v in sorted(pixel_sizes.items())})
    for f in failures[:10]:
        print(f"        FAILURE {f}")
    check("every tile decompressed to its exact expected size", failures, [])
    check("a meaningful number of tiles was exercised", total_tiles > 2000, True)


def visible_paint_layers(nodes):
    """Visible paint layers, bottom-up, skipping hidden groups entirely."""
    out = []
    for node in reversed(nodes):  # tree is top-down; reversed == Krita's order
        if not node["visible"]:
            continue
        if node["children"]:
            out.extend(visible_paint_layers(node["children"]))
        elif node["nodetype"] == "paintlayer" and node["filename"]:
            out.append(node)
    return out


def composite(path, order):
    """Alpha-over every visible paint layer, bottom-up, as Krita would."""
    info = kra.probe(path)
    w, h = info["width"], info["height"]
    doc, tree = kra.layer_tree(path)

    acc_rgb = np.zeros((h, w, 3), dtype=np.float32)
    acc_a = np.zeros((h, w), dtype=np.float32)
    used = 0

    for node in visible_paint_layers(tree):
        try:
            blob = kra.read_layer_data(path, doc, node["filename"])
            dp = kra.read_default_pixel(path, doc, node["filename"])
            buf, _ = klayers.decode_layer(blob, w, h, order=order,
                                          default_pixel=dp)
        except (kra.KraError, klayers.LayerError, lzf.LzfError):
            continue
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
        s_rgb = arr[:, :, :3].astype(np.float32) / 255.0
        s_a = (arr[:, :, 3].astype(np.float32) / 255.0) * (
            node["opacity"] / 255.0
        )
        out_a = s_a + acc_a * (1.0 - s_a)
        safe = np.maximum(out_a, 1e-6)[:, :, None]
        acc_rgb = (
            s_rgb * s_a[:, :, None]
            + acc_rgb * (acc_a * (1.0 - s_a))[:, :, None]
        ) / safe
        acc_a = out_a
        used += 1

    rgb = np.clip(acc_rgb * 255.0 + 0.5, 0, 255).astype(np.uint8)
    alpha = np.clip(acc_a * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return rgb, alpha, used, (w, h)


def part_b_composite():
    print("\n--- B. end-to-end: composite visible layers vs Krita's own ---")
    target = None
    for p in all_templates():
        if os.path.basename(p) == COMPOSITE_DOC:
            target = p
            break
    if target is None:
        print("  (skipped: template not present)")
        return

    tmp = tempfile.mkdtemp(prefix="kra_comp_")
    merged_png = os.path.join(tmp, "merged.png")
    kra.extract_composite(target, merged_png)
    merged = load_png_rgba(merged_png)
    note("document", f"{os.path.basename(target)} {merged.shape[1]}x{merged.shape[0]}")

    scores = []
    for order in itertools.permutations(range(4)):
        try:
            rgb, alpha, used, _ = composite(target, order)
        except Exception as exc:
            scores.append((float("inf"), order, str(exc)))
            continue
        mask = merged[:, :, 3] > 250
        if mask.sum() < 1000:
            mask = np.ones(merged.shape[:2], dtype=bool)
        err = np.abs(
            rgb[mask].astype(np.int16) - merged[:, :, :3][mask].astype(np.int16)
        ).mean()
        scores.append((float(err), order, ""))

    scores.sort(key=lambda s: s[0])
    print("        best 6 permutations (mean abs RGB error):")
    for err, order, msg in scores[:6]:
        tag = " <- module default" if order == (2, 1, 0, 3) else ""
        print(f"          {order}  err={err:9.4f}{tag} {msg}")

    best_err, best_order, _ = scores[0]
    rgb, alpha, used, (w, h) = composite(target, best_order)
    note("visible paint layers composited", used)

    mask = merged[:, :, 3] > 250
    exact = (rgb[mask] == merged[:, :, :3][mask]).all(axis=-1)
    note("pixels byte-identical", f"{exact.mean() * 100:.3f}%")
    note("alpha agreement",
         f"{(alpha == merged[:, :, 3]).mean() * 100:.3f}%")

    runner_up = next((e for e, o, _ in scores if o != best_order), None)
    note("margin over next-best order", f"{runner_up:.4f} vs {best_err:.4f}")

    check("composite matches Krita's within rounding", best_err < 0.01, True)
    check("alpha plane is correctly identified (index 3)", best_order[3], 3)
    check("winner is BGRA (2,1,0,3)", best_order, (2, 1, 0, 3))
    check("module default equals the empirical winner",
          klayers.PIXEL_LAYOUTS[4][3], best_order)
    check("nearly every pixel is byte-identical to Krita's composite",
          exact.mean() > 0.995, True)
    # The document is close to greyscale, so the margin is small in absolute
    # terms; it is the ratio that makes BGRA unambiguous here.
    check("winner beats the next order by a wide ratio",
          runner_up > best_err * 5, True)


def part_c_png_roundtrip():
    print("\n--- C. PNG writer round-trip ---")
    tmp = tempfile.mkdtemp(prefix="kra_png_")
    w, h = 61, 37  # deliberately not tile-aligned
    rng = np.random.default_rng(7)
    src = rng.integers(0, 256, size=(h, w, 4), dtype=np.uint8)
    out = os.path.join(tmp, "rt.png")
    klayers.write_png(out, w, h, src.tobytes())
    check("no .part residue", os.path.exists(out + ".part"), False)
    back = load_png_rgba(out)
    check("dimensions preserved", back.shape, (h, w, 4))
    check("pixels bit-exact through Blender's PNG reader",
          np.array_equal(back, src), True)

    try:
        klayers.write_png(out, w, h, b"\x00" * 10)
        check("rejects wrong-sized buffer", False, True)
    except klayers.LayerError:
        check("rejects wrong-sized buffer", True, True)


def part_d_lzf_unit():
    print("\n--- D. LZF edge cases ---")
    # A literal-only stream.
    payload = b"".join(bytes([31]) + bytes(range(32)) for _ in range(4))
    check("literal runs", lzf.decompress(payload, 128), bytes(range(32)) * 4)

    # Overlapping back-reference (run-length encoding of a repeated byte).
    # literal 'A', then a back-reference of length 3 at offset 1.
    stream = bytes([0, 0x41]) + bytes([(1 << 5) | 0, 0])
    check("overlapping back-reference expands", lzf.decompress(stream, 4), b"AAAA")

    for bad, label in [
        (bytes([31]) + b"short", "truncated literal run"),
        (bytes([0x20, 0xFF]), "back-reference before output start"),
    ]:
        try:
            lzf.decompress(bad, 64)
            check(f"rejects {label}", False, True)
        except lzf.LzfError:
            check(f"rejects {label}", True, True)

    try:
        lzf.decompress(bytes([0, 0x41]), 99)
        check("rejects short output", False, True)
    except lzf.LzfError:
        check("rejects short output", True, True)


def part_e_color_order():
    """Settle red-vs-blue against a colorful, Krita-authored document."""
    print("\n--- E. red/blue disambiguation (Krita-authored color doc) ---")
    if not (COLOR_KRA and COLOR_PNG
            and os.path.exists(COLOR_KRA) and os.path.exists(COLOR_PNG)):
        print("  (skipped: set KRA_COLOR_DOC and KRA_COLOR_PNG to a Krita-")
        print("   authored .kra and the PNG it was converted from)")
        return

    truth = load_png_rgba(COLOR_PNG)
    h, w = truth.shape[:2]
    note("truth", f"{os.path.basename(COLOR_PNG)} {w}x{h}")

    info = kra.probe(COLOR_KRA)
    check("Krita kept the canvas size", (info["width"], info["height"]), (w, h))

    doc, tree = kra.layer_tree(COLOR_KRA)
    paints = visible_paint_layers(tree)
    note("layers", [n["name"] for n in paints])
    if not paints:
        check("document has a paint layer", False, True)
        return

    node = paints[-1]
    blob = kra.read_layer_data(COLOR_KRA, doc, node["filename"])
    dp = kra.read_default_pixel(COLOR_KRA, doc, node["filename"])

    scores = []
    for order in itertools.permutations(range(4)):
        try:
            buf, _ = klayers.decode_layer(blob, w, h, order=order,
                                          default_pixel=dp)
        except (klayers.LayerError, lzf.LzfError):
            continue
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
        err = np.abs(arr.astype(np.int16) - truth.astype(np.int16)).mean()
        scores.append((float(err), order))

    scores.sort()
    print("        best 4 permutations (mean abs RGBA error):")
    for err, order in scores[:4]:
        tag = " <- module default" if order == (2, 1, 0, 3) else ""
        print(f"          {order}  err={err:9.4f}{tag}")

    best_err, best_order = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else float("inf")
    check("a permutation reproduces the source exactly", best_err < 1.0, True)
    check("the winner is unambiguous", runner_up > best_err + 5.0, True)
    check("winner is BGRA (2,1,0,3)", best_order, (2, 1, 0, 3))
    check("module default equals the empirical winner",
          klayers.PIXEL_LAYOUTS[4][3], best_order)

    buf, _ = klayers.decode_layer(blob, w, h, default_pixel=dp)
    arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
    note("red quadrant", arr[h // 4, w // 4].tolist())
    note("green quadrant", arr[h // 4, 3 * w // 4].tolist())
    note("blue quadrant", arr[3 * h // 4, w // 4].tolist())
    check("pixels byte-identical to the source PNG",
          np.array_equal(arr, truth), True)


def main():
    print("Blender", bpy.app.version_string, "| numpy", np.__version__)
    part_d_lzf_unit()
    part_a_structural()
    part_b_composite()
    part_c_png_roundtrip()
    part_e_color_order()
    total, passed = len(_results), sum(_results)
    print(f"\n{'=' * 52}\n{passed}/{total} checks passed\n{'=' * 52}")
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
