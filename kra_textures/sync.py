"""Tracking and auto-reload of .kra-backed images.

An image datablock is "tracked" when it carries a ``kra_path`` custom
property. Everything needed to resurrect it lives on the datablock itself,
so tracking survives saving and reopening the .blend without a separate
sidecar file.

Custom properties written onto the image:

    kra_path         absolute path of the source .kra
    kra_sig          "<mtime_ns>:<size>" of the .kra when we last extracted
    kra_auto         1/0, per-image auto-reload opt-out
    kra_entry        which zip entry supplied the pixels (composites only)
    kra_error        last hard error message, absent when healthy
    kra_warning      non-fatal caveat, e.g. an unreproduced blend mode

Layer-backed images carry these as well, and are the only ones with
``kra_layer`` set:

    kra_layer        layer uuid (or file name) identifying it in the document
    kra_layer_name   display name, refreshed on every reload
    kra_layer_kind   "group" or the Krita nodetype
    kra_layer_hash   hash of the layer's *compressed* bytes, so a save that
                     touched other layers skips this one's expensive decode
"""

import hashlib
import os

import bpy

from . import kra, layers as klayers

CACHE_SUBDIR = "kra_textures_cache"

# mtime_ns and size are stored joined in a string: Blender's integer ID
# properties are 32-bit and would overflow on nanosecond timestamps.
_SIG_KEY = "kra_sig"

_timer_running = False


def cache_dir():
    return bpy.utils.user_resource("DATAFILES", path=CACHE_SUBDIR, create=True)


def cache_path(kra_path, layer=None):
    return os.path.join(cache_dir(), kra.cache_name_for(kra_path, layer))


def image_cache_path(img):
    """Cache file backing a tracked image, layer-aware."""
    return cache_path(img["kra_path"], img.get("kra_layer"))


def prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except (KeyError, AttributeError):
        return None


def tracked_images():
    return [
        img for img in bpy.data.images
        if img.get("kra_path") and img.library is None
    ]


def is_tracked(img):
    return bool(img and img.get("kra_path"))


def _sig_str(sig):
    return f"{sig[0]}:{sig[1]}"


def _redraw():
    wm = bpy.context.window_manager
    if not wm:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type in {"IMAGE_EDITOR", "VIEW_3D", "NODE_EDITOR", "PROPERTIES"}:
                area.tag_redraw()


# --------------------------------------------------------------------------
# layer catalog
# --------------------------------------------------------------------------

# path -> {"sig", "doc", "tree", "size"}. maindoc.xml only, so refreshing is
# cheap enough to do whenever the file changes; panels read this instead of
# touching the zip during draw.
_catalog = {}


def layer_catalog(path, force=False):
    """Cached layer tree for a .kra, refreshed when the file changes."""
    path = os.path.abspath(path)
    sig = kra.stat_signature(path)
    entry = _catalog.get(path)
    if entry is not None and not force and entry["sig"] == sig:
        return entry

    info = kra.probe(path)
    doc, tree = kra.layer_tree(path)
    entry = {
        "sig": sig,
        "doc": doc,
        "tree": tree,
        "size": (info["width"], info["height"]),
    }
    _catalog[path] = entry
    return entry


def catalog_if_known(path):
    """Whatever is cached, without touching the disk. For draw callbacks."""
    return _catalog.get(os.path.abspath(path))


def forget_catalog(path=None):
    if path is None:
        _catalog.clear()
    else:
        _catalog.pop(os.path.abspath(path), None)


def layer_key(node):
    """Stable identity for a layer: uuid when present, else its file name."""
    return node.get("uuid") or node.get("filename") or node.get("name", "")


def find_layer(tree, key):
    for node in kra.flatten_tree(tree):
        if layer_key(node) == key:
            return node
    return None


# Flattening a group composites its children with plain alpha-over. Anything
# else Krita can do to a child (multiply, screen, masks...) is not reproduced,
# so those layers are reported rather than silently mis-composited.
SUPPORTED_BLEND = {"normal", "svg:src-over", "inherit_alpha"}


def _group_stack(path, doc, node):
    """Bottom-first (buffer, opacity) list for a group's visible children.

    Also returns the set of blend modes encountered that this flattener
    cannot reproduce, so callers can warn instead of quietly being wrong.
    """
    entry = layer_catalog(path)
    w, h = entry["size"]
    stack = []
    unsupported = set()
    for child in reversed(node["children"]):  # tree is top-first
        if not child["visible"]:
            continue
        buf = _decode_node(path, doc, child)
        if buf is None:
            continue
        if child["composite"] not in SUPPORTED_BLEND:
            unsupported.add(child["composite"])
        stack.append((buf, child["opacity"] / 255.0))
    return stack, w, h, unsupported


def _decode_node(path, doc, node, warnings=None):
    """RGBA8 buffer for a layer, flattening groups. None if undecodable."""
    entry = layer_catalog(path)
    w, h = entry["size"]

    if node["children"]:
        stack, w, h, unsupported = _group_stack(path, doc, node)
        if warnings is not None:
            warnings.update(unsupported)
        if not stack:
            return None
        return klayers.composite_over(stack, w, h)

    if not node["filename"]:
        return None
    blob = kra.read_layer_data(path, doc, node["filename"])
    default = kra.read_default_pixel(path, doc, node["filename"])
    buf, _stats = klayers.decode_layer(blob, w, h, default_pixel=default)
    return buf


def _node_content_hash(path, doc, node):
    """Hash a layer's *compressed* bytes, without decoding them.

    Inflating a zip entry is orders of magnitude cheaper than LZF-decoding
    it in Python, so this lets a save that touched one layer skip re-decoding
    all the others.
    """
    h = hashlib.sha1()
    targets = kra.flatten_tree([node]) if node["children"] else [node]
    for n in targets:
        h.update(str(layer_key(n)).encode())
        h.update(f"{n['visible']}:{n['opacity']}:{n['composite']}".encode())
        if not n["filename"]:
            continue
        try:
            h.update(kra.read_layer_data(path, doc, n["filename"]))
        except kra.KraError:
            h.update(b"<missing>")
    return h.hexdigest()


def _refresh_layer(img, path, sig, force):
    """Re-decode one layer-backed image."""
    key = img["kra_layer"]
    try:
        entry = layer_catalog(path, force=True)
    except kra.KraNotReady:
        return False, None
    except kra.KraError as exc:
        img["kra_error"] = str(exc)
        img[_SIG_KEY] = _sig_str(sig)
        return False, str(exc)

    node = find_layer(entry["tree"], key)
    if node is None:
        msg = f"Layer {img.get('kra_layer_name', key)!r} no longer exists"
        img["kra_error"] = msg
        img[_SIG_KEY] = _sig_str(sig)
        return False, msg

    try:
        content = _node_content_hash(path, entry["doc"], node)
        if not force and content == img.get("kra_layer_hash"):
            # File changed but this layer's pixels did not.
            img[_SIG_KEY] = _sig_str(sig)
            img.pop("kra_error", None)
            return False, None

        warnings = set()
        buf = _decode_node(path, entry["doc"], node, warnings)
        if buf is None:
            msg = f"Layer {node['name']!r} has no pixel data"
            img["kra_error"] = msg
            img[_SIG_KEY] = _sig_str(sig)
            return False, msg
        w, h = entry["size"]
        dest = cache_path(path, key)
        klayers.write_png(dest, w, h, buf)
    except kra.KraNotReady:
        return False, None
    except (kra.KraError, klayers.LayerError) as exc:
        msg = str(exc)
        img["kra_error"] = msg
        img[_SIG_KEY] = _sig_str(sig)
        return False, msg

    if bpy.path.abspath(img.filepath) != dest:
        img.filepath = dest
    img.reload()

    img[_SIG_KEY] = _sig_str(sig)
    img["kra_layer_hash"] = content
    img["kra_layer_name"] = node["name"]
    _set_blend_warning(img, warnings)
    img.pop("kra_error", None)
    return True, None


def _set_blend_warning(img, warnings):
    """Record blend modes that flattening could not honour."""
    if warnings:
        modes = ", ".join(sorted(warnings))
        img["kra_warning"] = (
            f"Flattened with alpha-over only; this group uses {modes}, "
            "which Krita applies but this add-on does not"
        )
    else:
        img.pop("kra_warning", None)


def load_layer(path, node, colorspace=None, reuse=True):
    """Create (or reuse) an image datablock backed by one .kra layer."""
    path = os.path.abspath(path)
    entry = layer_catalog(path, force=True)
    key = layer_key(node)
    w, h = entry["size"]

    if reuse:
        for img in tracked_images():
            if img["kra_path"] == path and img.get("kra_layer") == key:
                refresh(img, force=True)
                return img

    warnings = set()
    buf = _decode_node(path, entry["doc"], node, warnings)
    if buf is None:
        raise kra.KraError(
            f"Layer {node['name']!r} has no pixel data to extract"
        )
    dest = cache_path(path, key)
    klayers.write_png(dest, w, h, buf)

    img = bpy.data.images.load(dest, check_existing=False)
    img.name = f"{os.path.basename(path)} / {node['name']}"
    attach(img, path, colorspace or kra.guess_colorspace(path))
    img["kra_layer"] = key
    img["kra_layer_name"] = node["name"]
    img["kra_layer_kind"] = "group" if node["children"] else node["nodetype"]
    img["kra_layer_hash"] = _node_content_hash(path, entry["doc"], node)
    _set_blend_warning(img, warnings)
    sig = kra.stat_signature(path)
    if sig:
        img[_SIG_KEY] = _sig_str(sig)
    return img


def refresh(img, force=False):
    """Re-extract and reload ``img`` if its .kra changed.

    Returns (changed, message). ``message`` is None on success. A mid-save
    archive reports ``changed=False`` with no message and no state written,
    so the next tick retries.
    """
    path = img.get("kra_path")
    if not path:
        return False, "Image is not linked to a .kra"

    sig = kra.stat_signature(path)
    if sig is None:
        msg = f"Missing file: {path}"
        img["kra_error"] = msg
        return False, msg

    if not force and _sig_str(sig) == img.get(_SIG_KEY):
        return False, None

    if img.get("kra_layer"):
        return _refresh_layer(img, path, sig, force)

    dest = cache_path(path)
    try:
        entry = kra.extract_composite(path, dest)
    except kra.KraNotReady:
        # Krita is probably still writing. Leave kra_sig untouched so this
        # same save is picked up on a later tick.
        return False, None
    except kra.KraError as exc:
        msg = str(exc)
        img["kra_error"] = msg
        # Record the signature so a genuinely broken file is not retried
        # every tick; a re-save changes it and triggers a fresh attempt.
        img[_SIG_KEY] = _sig_str(sig)
        return False, msg

    if bpy.path.abspath(img.filepath) != dest:
        img.filepath = dest
    img.reload()

    img[_SIG_KEY] = _sig_str(sig)
    img["kra_entry"] = entry
    img.pop("kra_error", None)
    return True, None


def attach(img, kra_path, colorspace=None):
    """Mark an existing image datablock as backed by ``kra_path``."""
    img["kra_path"] = os.path.abspath(kra_path)
    img["kra_auto"] = 1
    img.alpha_mode = "STRAIGHT"
    if colorspace:
        try:
            img.colorspace_settings.name = colorspace
        except TypeError:
            pass  # unknown colorspace name in this OCIO config; keep default
    return img


def load(kra_path, colorspace=None, reuse=True):
    """Create (or reuse) an image datablock backed by ``kra_path``.

    Raises kra.KraError if the document cannot be read.
    """
    kra_path = os.path.abspath(kra_path)
    dest = cache_path(kra_path)

    # Fail before touching bpy.data so a bad file leaves nothing behind.
    entry = kra.extract_composite(kra_path, dest)

    if reuse:
        for img in tracked_images():
            # Must exclude layer-backed images: they share kra_path with the
            # composite, so matching on path alone would hand back a single
            # layer when the whole flattened document was asked for.
            if img["kra_path"] == kra_path and not img.get("kra_layer"):
                refresh(img, force=True)
                return img

    img = bpy.data.images.load(dest, check_existing=False)
    img.name = os.path.basename(kra_path)
    attach(img, kra_path, colorspace or kra.guess_colorspace(kra_path))
    sig = kra.stat_signature(kra_path)
    if sig:
        img[_SIG_KEY] = _sig_str(sig)
    img["kra_entry"] = entry
    return img


def refresh_all(force=False):
    changed, errors = 0, []
    for img in tracked_images():
        ok, msg = refresh(img, force=force)
        if ok:
            changed += 1
        if msg:
            errors.append((img.name, msg))
    if changed:
        _redraw()
    return changed, errors


# --------------------------------------------------------------------------
# timer
# --------------------------------------------------------------------------

def _tick():
    p = prefs()
    interval = p.interval if p else 1.0
    if p and not p.auto_reload:
        return interval

    changed = 0
    for img in tracked_images():
        if not img.get("kra_auto", 1):
            continue
        ok, _msg = refresh(img)
        if ok:
            changed += 1
    if changed:
        _redraw()
    return interval


def start_timer():
    global _timer_running
    if _timer_running or bpy.app.timers.is_registered(_tick):
        return
    # persistent so the watcher keeps running after opening another .blend
    bpy.app.timers.register(_tick, first_interval=1.0, persistent=True)
    _timer_running = True


def stop_timer():
    global _timer_running
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    _timer_running = False


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    """Re-extract any tracked image whose cache file no longer exists.

    The cache lives outside the .blend, so opening a file on a machine that
    has never seen these .kra documents (or after a cache clear) would
    otherwise show pink missing-texture images.
    """
    forget_catalog()
    for img in tracked_images():
        if not os.path.exists(image_cache_path(img)):
            refresh(img, force=True)
    start_timer()


def register():
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    start_timer()


def unregister():
    stop_timer()
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
