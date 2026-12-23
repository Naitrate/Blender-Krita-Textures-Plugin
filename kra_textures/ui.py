"""Sidebar panels.

Draw functions must stay cheap — no zip reading or stat calls here. Anything
worth showing is cached on the image datablock by sync.refresh().
"""

import os
import textwrap

import bpy

from . import kra, sync

# Which documents have their layer list expanded in the panel. Keyed by .kra
# path; purely cosmetic UI state, so a module dict is enough.
_expanded = set()

_KIND_ICONS = {
    "paintlayer": "IMAGE_DATA",
    "grouplayer": "FILE_FOLDER",
    "shapelayer": "OUTLINER_OB_CURVE",
    "clonelayer": "DUPLICATE",
    "adjustmentlayer": "MODIFIER",
    "filelayer": "LINKED",
    "filterlayer": "MODIFIER",
    "generatorlayer": "TEXTURE",
    "transparencymask": "MOD_MASK",
    "transformmask": "MOD_WARP",
}


def layer_icon(node):
    if node["children"]:
        return "FILE_FOLDER"
    return _KIND_ICONS.get(node["nodetype"], "QUESTION")


def loaded_layer_keys(path):
    """Layer keys of this document already present as image datablocks."""
    path = os.path.abspath(path)
    out = {}
    for img in sync.tracked_images():
        if img["kra_path"] == path and img.get("kra_layer"):
            out[img["kra_layer"]] = img
    return out


def _draw_auto_toggle(layout, img, text=""):
    """Draw the per-image pause toggle.

    Guarded: prop() on an absent custom property raises, and an exception in
    a draw callback repeats every redraw.
    """
    if "kra_auto" not in img:
        img["kra_auto"] = 1
    layout.prop(
        img, '["kra_auto"]', text=text, toggle=True,
        icon="PLAY" if img.get("kra_auto", 1) else "PAUSE",
    )


def _draw_error(layout, err):
    for line in textwrap.wrap(str(err), 34)[:4]:
        layout.label(text=line, icon="BLANK1")


class KRA_OT_toggle_layers(bpy.types.Operator):
    """Show or hide the layer list for this document"""

    bl_idname = "kra.toggle_layers"
    bl_label = "Toggle Layer List"

    kra_path: bpy.props.StringProperty(options={"SKIP_SAVE"})
    rescan: bpy.props.BoolProperty(default=True, options={"SKIP_SAVE"})

    def execute(self, context):
        path = os.path.abspath(self.kra_path)
        if path in _expanded:
            _expanded.discard(path)
        else:
            _expanded.add(path)
            if self.rescan:
                try:
                    sync.layer_catalog(path, force=True)
                except kra.KraError as exc:
                    self.report({"WARNING"}, str(exc))
        sync._redraw()
        return {"FINISHED"}


def _draw_image_row(box, img):
    err = img.get("kra_error")
    header = box.row(align=True)
    label = img.get("kra_layer_name") or "Composite"
    header.label(text=label, icon="ERROR" if err else (
        "FILE_FOLDER" if img.get("kra_layer_kind") == "group" else "IMAGE_DATA"
    ))
    _draw_auto_toggle(header, img)

    if err:
        _draw_error(box, err)
    warning = img.get("kra_warning")
    if warning and not err:
        for line in textwrap.wrap(str(warning), 34)[:4]:
            box.label(text=line, icon="BLANK1")

    info = box.row()
    info.enabled = False
    w, h = img.size
    info.label(text=f"{w} x {h}  ·  {img.colorspace_settings.name}")

    row = box.row(align=True)
    row.operator("kra.reload", text="Reload",
                 icon="FILE_REFRESH").image_name = img.name
    row.operator("kra.untrack", text="", icon="UNLINKED").image_name = img.name


def _draw_layer_list(box, path, context):
    entry = sync.catalog_if_known(path)
    if entry is None:
        box.operator(
            "kra.refresh_catalog", text="Scan Layers", icon="FILE_REFRESH"
        ).kra_path = path
        return

    loaded = loaded_layer_keys(path)
    flat = kra.flatten_tree(entry["tree"])

    head = box.row(align=True)
    head.label(text=f"{len(flat)} layers", icon="RENDERLAYERS")
    head.operator(
        "kra.refresh_catalog", text="", icon="FILE_REFRESH"
    ).kra_path = path

    col = box.column(align=True)
    for node in flat:
        key = sync.layer_key(node)
        row = col.row(align=True)

        # Indent to show nesting, the way Krita's docker does.
        if node["depth"]:
            pad = row.row()
            pad.enabled = False
            pad.label(text="", icon="BLANK1")
            for _ in range(node["depth"] - 1):
                pad.label(text="", icon="BLANK1")

        sub = row.row(align=True)
        sub.active = node["visible"]
        name = node["name"] or "(unnamed)"
        if node["opacity"] != 255:
            name += f"  {round(node['opacity'] / 2.55)}%"
        sub.label(text=name, icon=layer_icon(node))

        decodable = bool(node["children"] or node["filename"])
        if key in loaded:
            got = row.operator("kra.reload", text="", icon="FILE_REFRESH")
            got.image_name = loaded[key].name
        elif decodable:
            op = row.operator("kra.load_layer", text="", icon="IMPORT")
            op.kra_path = path
            op.layer_key = key
            op.add_node = False
        else:
            # Vector, clone and filter layers keep no pixels of their own.
            dim = row.row()
            dim.enabled = False
            dim.label(text="", icon="DOT")

    actions = box.row(align=True)
    op = actions.operator("kra.load_all_layers", text="All Visible")
    op.kra_path = path
    op.groups_only = False
    op = actions.operator("kra.load_all_layers", text="Groups Only")
    op.kra_path = path
    op.groups_only = True


def _draw_body(layout, context):
    p = sync.prefs()

    col = layout.column(align=True)
    col.operator("kra.load", text="Load .kra", icon="FILE_IMAGE")
    col.operator("kra.add_reference", text="Add Reference", icon="OUTLINER_OB_IMAGE")

    if p:
        row = layout.row(align=True)
        row.prop(p, "auto_reload", text="Auto-Reload", toggle=True,
                 icon="FILE_REFRESH")
        sub = row.row(align=True)
        sub.enabled = p.auto_reload
        sub.prop(p, "interval", text="")

    images = sync.tracked_images()
    if not images:
        layout.label(text="No Krita documents loaded", icon="INFO")
        return

    layout.operator("kra.reload_all", icon="FILE_REFRESH")

    # Group by source document, so a composite and its layers sit together.
    docs = {}
    for img in images:
        docs.setdefault(img["kra_path"], []).append(img)

    for path, imgs in sorted(docs.items()):
        box = layout.box()

        header = box.row(align=True)
        header.label(text=os.path.basename(path), icon="FILE_IMAGE")
        header.operator(
            "kra.open_in_krita", text="", icon="GREASEPENCIL"
        ).image_name = imgs[0].name

        expanded = os.path.abspath(path) in _expanded
        toggle = header.operator(
            "kra.toggle_layers", text="",
            icon="TRIA_DOWN" if expanded else "TRIA_RIGHT",
        )
        toggle.kra_path = path

        loc = box.row()
        loc.enabled = False
        loc.label(text=os.path.dirname(path) or "—")

        composites = [i for i in imgs if not i.get("kra_layer")]
        layer_imgs = [i for i in imgs if i.get("kra_layer")]

        for img in composites:
            _draw_image_row(box.box(), img)
        for img in sorted(layer_imgs, key=lambda i: i.name):
            _draw_image_row(box.box(), img)

        if expanded:
            _draw_layer_list(box.box(), path, context)


class KRA_PT_view3d(bpy.types.Panel):
    bl_label = "Krita Textures"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Krita"

    def draw(self, context):
        _draw_body(self.layout, context)


class KRA_PT_node_editor(bpy.types.Panel):
    bl_label = "Krita Textures"
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Krita"

    @classmethod
    def poll(cls, context):
        return context.space_data and context.space_data.tree_type in {
            "ShaderNodeTree",
            "CompositorNodeTree",
        }

    def draw(self, context):
        _draw_body(self.layout, context)


class KRA_PT_image_editor(bpy.types.Panel):
    bl_label = "Krita Source"
    bl_space_type = "IMAGE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Image"

    @classmethod
    def poll(cls, context):
        return sync.is_tracked(getattr(context.space_data, "image", None))

    def draw(self, context):
        img = context.space_data.image
        layout = self.layout

        err = img.get("kra_error")
        if err:
            _draw_error(layout, err)

        col = layout.column(align=True)
        col.enabled = False
        col.label(text=os.path.basename(img.get("kra_path", "")), icon="FILE_IMAGE")
        if img.get("kra_layer_name"):
            col.label(text=f"Layer: {img['kra_layer_name']}",
                      icon="BLANK1")
        col.label(text=f"{img.size[0]} x {img.size[1]}")

        _draw_auto_toggle(layout, img, text="Auto-Reload")

        row = layout.row(align=True)
        row.operator("kra.reload", text="Reload", icon="FILE_REFRESH").image_name = img.name
        row.operator(
            "kra.open_in_krita", text="Open in Krita", icon="GREASEPENCIL"
        ).image_name = img.name


classes = (
    KRA_OT_toggle_layers,
    KRA_PT_view3d,
    KRA_PT_node_editor,
    KRA_PT_image_editor,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
