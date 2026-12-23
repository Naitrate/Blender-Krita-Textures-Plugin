"""Parser tests that run without Blender.

    python3 tests/test_kra.py
"""

import os
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "kra_textures")
)
import kra  # noqa: E402

TEMPLATES = (
    "/home/Bryce/.local/share/Steam/steamapps/common/Krita/krita.appdir"
    "/usr/share/krita/templates"
)

_results = []


def check(label, got, want):
    ok = got == want
    _results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}"
          + ("" if ok else f": got {got!r}, want {want!r}"))


def real_kra_files():
    if not os.path.isdir(TEMPLATES):
        return []
    return sorted(
        subprocess.run(
            ["find", TEMPLATES, "-iname", "*.kra"], capture_output=True, text=True
        ).stdout.split()
    )


def main():
    tmp = tempfile.mkdtemp(prefix="kra_unit_")

    print("--- real Krita documents ---")
    files = real_kra_files()
    if not files:
        print("  (skipped: Krita templates not installed)")
    else:
        probed = merged = nomerged = 0
        for f in files:
            try:
                info = kra.probe(f)
                probed += 1
                assert info["width"] > 0 and info["height"] > 0, f
            except kra.KraError as exc:
                print(f"  [FAIL] probe {os.path.basename(f)}: {exc}")
                _results.append(False)
                continue
            try:
                kra.extract_composite(f, os.path.join(tmp, kra.cache_name_for(f)))
                merged += 1
            except kra.KraError:
                nomerged += 1
        check(f"probed all {len(files)} documents", probed, len(files))
        print(f"  ({merged} had mergedimage.png, {nomerged} were blank templates)")

    print("\n--- colorspace heuristic ---")
    for name, want in [
        ("wood_basecolor.kra", "sRGB"),
        ("char_diffuse.kra", "sRGB"),
        ("albedo.kra", "sRGB"),
        ("wood_roughness.kra", "Non-Color"),
        ("brick_NORMAL.kra", "Non-Color"),
        ("wall_ao.kra", "Non-Color"),
        ("terrain_height.kra", "Non-Color"),
        ("skin_mask.kra", "Non-Color"),
        ("plate_metallic.kra", "Non-Color"),
    ]:
        check(f"{name} -> {want}", kra.guess_colorspace(name), want)

    print("\n--- autosave detection ---")
    check("plain document", kra.looks_like_autosave("char.kra"), False)
    check("hidden sibling", kra.looks_like_autosave(".char.kra"), True)
    check("autosave suffix", kra.looks_like_autosave("char-autosave.kra"), True)
    check("autosave mixed case", kra.looks_like_autosave("c.AutoSave.kra"), True)

    print("\n--- extension check ---")
    check("is_kra .kra", kra.is_kra("a/b.kra"), True)
    check("is_kra .KRA", kra.is_kra("a/b.KRA"), True)
    check("is_kra .png", kra.is_kra("a/b.png"), False)

    print("\n--- cache naming ---")
    a, b = "/proj/a/tex.kra", "/proj/b/tex.kra"
    check("deterministic", kra.cache_name_for(a), kra.cache_name_for(a))
    check("no collision across dirs", kra.cache_name_for(a) != kra.cache_name_for(b), True)
    check("ends in .png", kra.cache_name_for(a).endswith(".png"), True)
    odd = kra.cache_name_for("/p/we ird:name*?.kra")
    check("sanitizes unsafe chars",
          all(c not in odd for c in ' :*?/\\'), True)

    print("\n--- failure modes ---")
    missing = os.path.join(tmp, "nope.kra")
    try:
        kra.probe(missing)
        check("missing file raises", False, True)
    except kra.KraNotReady:
        check("missing file is a hard error, not retryable", False, True)
    except kra.KraError:
        check("missing file raises KraError", True, True)

    empty = os.path.join(tmp, "empty.kra")
    open(empty, "wb").close()
    try:
        kra.probe(empty)
        check("empty file raises", False, True)
    except kra.KraNotReady:
        check("empty file is retryable (mid-save)", True, True)
    except kra.KraError:
        check("empty file is retryable (mid-save)", False, True)

    notzip = os.path.join(tmp, "notzip.kra")
    with open(notzip, "wb") as fh:
        fh.write(b"this is not a zip archive at all")
    try:
        kra.probe(notzip)
        check("garbage raises", False, True)
    except kra.KraNotReady:
        check("garbage is retryable", True, True)
    except kra.KraError:
        check("garbage is retryable", False, True)

    # A valid zip that simply is not a Krita document must be a hard error:
    # retrying forever would never help.
    plainzip = os.path.join(tmp, "plain.kra")
    with zipfile.ZipFile(plainzip, "w") as zf:
        zf.writestr("hello.txt", "not krita")
    try:
        kra.probe(plainzip)
        check("non-Krita zip raises", False, True)
    except kra.KraNotReady:
        check("non-Krita zip is a hard error", False, True)
    except kra.KraError:
        check("non-Krita zip is a hard error", True, True)

    print("\n--- truncation is retryable at every cut point ---")
    if files:
        src = next((f for f in files if _has_merged(f)), None)
        if src:
            data = open(src, "rb").read()
            retryable = 0
            cuts = [int(len(data) * r) for r in (0.1, 0.25, 0.5, 0.75, 0.9)]
            for cut in cuts:
                t = os.path.join(tmp, "t.kra")
                with open(t, "wb") as fh:
                    fh.write(data[:cut])
                try:
                    kra.extract_composite(t, os.path.join(tmp, "t.png"))
                except kra.KraNotReady:
                    retryable += 1
                except kra.KraError:
                    pass
            check(f"all {len(cuts)} truncations retryable", retryable, len(cuts))

    print("\n--- atomic write leaves no .part behind ---")
    if files:
        src = next((f for f in files if _has_merged(f)), None)
        if src:
            dest = os.path.join(tmp, "atomic.png")
            kra.extract_composite(src, dest)
            check("destination written", os.path.exists(dest), True)
            check("no .part residue", os.path.exists(dest + ".part"), False)

    total, passed = len(_results), sum(_results)
    print(f"\n{'=' * 46}\n{passed}/{total} checks passed\n{'=' * 46}")
    sys.exit(0 if passed == total else 1)


def _has_merged(path):
    try:
        with zipfile.ZipFile(path) as zf:
            return kra.MERGED in zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return False


if __name__ == "__main__":
    main()
