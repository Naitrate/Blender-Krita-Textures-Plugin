"""Pure-Python .kra reading. No bpy imports here, so this stays testable
outside Blender.

A .kra file is a ZIP archive. The parts we care about:

    mimetype                  "application/x-kra" (sometimes zero bytes)
    maindoc.xml               canvas size, colorspace, layer tree
    mergedimage.png           full-resolution flattened composite
    preview.png               small thumbnail (fallback only)
    <docname>/layers/...      per-layer pixels in Krita's LZF tile format

We only read the flattened composite. Krita has already resolved filter
layers, masks, group blending and clones into it, which is exactly what a
texture map wants.
"""

import hashlib
import os
import re
import zipfile
from xml.etree import ElementTree

MERGED = "mergedimage.png"
PREVIEW = "preview.png"
MAINDOC = "maindoc.xml"

# Krita's maindoc.xml uses this namespace on every element.
_NS = "{http://www.calligra.org/DTD/krita}"

# Substrings that mean a texture holds data rather than color. Checked against
# the filename so painting a roughness map doesn't get sRGB-decoded.
_NON_COLOR_HINTS = (
    "rough", "metal", "normal", "_nrm", "-nrm", "height", "displace",
    "_disp", "-disp", "bump", "_ao", "-ao", "ambientocclusion", "occlusion",
    "mask", "alpha", "opacity", "specular", "_spec", "-spec", "gloss",
    "curvature", "cavity", "thickness", "transmission", "_id", "-id",
)


class KraError(Exception):
    """A .kra file could not be read."""


class KraNotReady(KraError):
    """The archive is present but incomplete — most likely mid-save.

    Krita does not always land the file atomically, so a truncated or
    still-growing zip is an expected, transient condition. Callers should
    back off and retry rather than report an error.
    """


def is_kra(path):
    return os.path.splitext(path)[1].lower() == ".kra"


def looks_like_autosave(path):
    """Krita litters working directories with autosave siblings.

    They are valid .kra files but they are not the user's document, and
    picking one up would silently pin the texture to a stale snapshot.
    """
    name = os.path.basename(path)
    return name.startswith(".") or "autosave" in name.lower()


def guess_colorspace(path):
    """Return 'Non-Color' or 'sRGB' based on the filename."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    return "Non-Color" if any(h in stem for h in _NON_COLOR_HINTS) else "sRGB"


def cache_name_for(path, layer=None):
    """Stable cache filename for a .kra path, optionally for one layer.

    The hash keeps two same-named .kra files in different folders from
    colliding; the readable stem keeps the cache directory browsable.
    """
    full = os.path.abspath(path)
    key = full if layer is None else f"{full}\x00{layer}"
    digest = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", stem)[:40] or "kra"
    if layer is not None:
        tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(layer))[:24]
        stem = f"{stem}-{tag}"
    return f"{stem}-{digest}.png"


def _open(path):
    if not os.path.isfile(path):
        raise KraError(f"No such file: {path}")
    try:
        zf = zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        # Almost always a half-written save rather than a corrupt document.
        raise KraNotReady(f"Incomplete or not a zip archive: {exc}") from exc
    except OSError as exc:
        raise KraError(f"Could not open {path}: {exc}") from exc

    if MAINDOC not in zf.namelist():
        zf.close()
        raise KraError(f"Not a Krita document (no {MAINDOC})")
    return zf


def probe(path):
    """Read canvas metadata without extracting pixels."""
    with _open(path) as zf:
        names = set(zf.namelist())
        info = {
            "path": os.path.abspath(path),
            "has_merged": MERGED in names,
            "has_preview": PREVIEW in names,
            "width": 0,
            "height": 0,
            "name": "",
            "colorspace": "",
            "profile": "",
            "layer_count": 0,
        }
        try:
            root = ElementTree.fromstring(zf.read(MAINDOC))
        except (ElementTree.ParseError, zipfile.BadZipFile, EOFError) as exc:
            raise KraNotReady(f"Could not parse {MAINDOC}: {exc}") from exc

        image = root.find(f"{_NS}IMAGE")
        if image is None:
            image = root.find("IMAGE")  # tolerate a missing namespace
        if image is not None:
            info["width"] = int(image.get("width") or 0)
            info["height"] = int(image.get("height") or 0)
            info["name"] = image.get("name") or ""
            info["colorspace"] = image.get("colorspacename") or ""
            info["profile"] = image.get("profile") or ""
            # Count every <layer> at any depth, groups included.
            info["layer_count"] = sum(
                1 for el in image.iter() if el.tag in (f"{_NS}layer", "layer")
            )
        return info


def extract_composite(path, out_png):
    """Extract the flattened composite to ``out_png``.

    Writes to a sidecar temp file and renames, so a reader (Blender) never
    observes a partially written PNG. Returns the entry name used.
    """
    with _open(path) as zf:
        names = set(zf.namelist())
        # Deliberately no preview.png fallback. preview.png is a ~256px
        # thumbnail; substituting it for a 4K canvas would hand back a
        # silently wrong-resolution texture, which is worse than failing.
        # Krita writes mergedimage.png on every real save, so a document
        # lacking it is a blank template or was written by another tool.
        if MERGED not in names:
            raise KraError(
                f"{os.path.basename(path)} has no {MERGED} (only a small "
                "thumbnail). Open it in Krita and save once — Krita writes the "
                "merged composite on save."
            )
        entry = MERGED
        try:
            data = zf.read(entry)
        except (zipfile.BadZipFile, EOFError, OSError) as exc:
            raise KraNotReady(f"Truncated {entry}: {exc}") from exc

    if not data:
        raise KraNotReady(f"{entry} was empty")
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise KraError(f"{entry} is not a PNG")

    os.makedirs(os.path.dirname(out_png), exist_ok=True)
    tmp = out_png + ".part"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, out_png)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise KraError(f"Could not write cache file {out_png}: {exc}") from exc
    return entry


def _layer_node(el, depth):
    def attr(name, default=""):
        return el.get(name, default)

    def flag(name, default="1"):
        return attr(name, default) in ("1", "true", "True")

    try:
        opacity = int(attr("opacity", "255"))
    except ValueError:
        opacity = 255

    return {
        "name": attr("name"),
        "uuid": attr("uuid"),
        "filename": attr("filename"),
        "nodetype": attr("nodetype", "paintlayer"),
        "visible": flag("visible"),
        "opacity": opacity,
        "composite": attr("compositeop", "normal"),
        "x": int(attr("x", "0") or 0),
        "y": int(attr("y", "0") or 0),
        "depth": depth,
        "children": [],
    }


def _walk_layers(container, depth):
    """Krita nests a <layers> element inside each group layer."""
    out = []
    for el in container:
        tag = el.tag.split("}")[-1]
        if tag != "layer":
            continue
        node = _layer_node(el, depth)
        for child in el:
            if child.tag.split("}")[-1] == "layers":
                node["children"] = _walk_layers(child, depth + 1)
        out.append(node)
    # maindoc.xml lists the topmost layer first, which is already the order
    # Krita's layer docker shows. Reversing this list gives bottom-to-top
    # compositing order.
    return out


def layer_tree(path):
    """Return (doc_name, [layer nodes]) parsed from maindoc.xml.

    Cheap: reads only the XML, never the pixel data.
    """
    with _open(path) as zf:
        try:
            root = ElementTree.fromstring(zf.read(MAINDOC))
        except (ElementTree.ParseError, zipfile.BadZipFile, EOFError) as exc:
            raise KraNotReady(f"Could not parse {MAINDOC}: {exc}") from exc

    image = root.find(f"{_NS}IMAGE")
    if image is None:
        image = root.find("IMAGE")
    if image is None:
        raise KraError("maindoc.xml has no IMAGE element")

    doc_name = image.get("name") or ""
    layers = []
    for el in image:
        if el.tag.split("}")[-1] == "layers":
            layers = _walk_layers(el, 0)
            break
    return doc_name, layers


def flatten_tree(nodes):
    """Depth-first flatten, preserving display order."""
    out = []
    for node in nodes:
        out.append(node)
        out.extend(flatten_tree(node["children"]))
    return out


def _layer_member(zf, doc_name, filename, suffix=""):
    """Locate a layer's data entry, tolerating an unexpected doc name."""
    wanted = f"{doc_name}/layers/{filename}{suffix}"
    names = zf.namelist()
    if wanted in names:
        return wanted
    tail = f"/layers/{filename}{suffix}"
    for name in names:
        if name.endswith(tail):
            return name
    return None


def read_layer_data(path, doc_name, filename):
    """Raw tile-format bytes for one layer."""
    with _open(path) as zf:
        member = _layer_member(zf, doc_name, filename)
        if member is None:
            raise KraError(f"No pixel data for layer file {filename!r}")
        try:
            return zf.read(member)
        except (zipfile.BadZipFile, EOFError, OSError) as exc:
            raise KraNotReady(f"Truncated layer {filename}: {exc}") from exc


def read_default_pixel(path, doc_name, filename):
    """The layer's fill value for untiled area; None when absent."""
    with _open(path) as zf:
        member = _layer_member(zf, doc_name, filename, ".defaultpixel")
        if member is None:
            return None
        try:
            return zf.read(member)
        except (zipfile.BadZipFile, EOFError, OSError):
            return None


def stat_signature(path):
    """(mtime_ns, size) used to detect a save. None if the file is gone."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)
