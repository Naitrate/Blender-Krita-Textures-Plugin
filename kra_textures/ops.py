"""Operators: load, reload, open in Krita, untrack, clear cache."""

import os
import shutil
import subprocess

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from . import kra, sync
from . import layers as klayers

_COLORSPACE_ITEMS = (
    ("AUTO", "Auto", "sRGB, or Non-Color when the filename looks like a data map"),
    ("sRGB", "sRGB", "Color data (base color, emission)"),
    ("Non-Color", "Non-Color", "Data (roughness, metallic, normal, height, masks)"),
)


def _image_from_ctx(op, context):
    """Resolve the image an operator should act on."""
    if getattr(op, "image_name", ""):
        return bpy.data.images.get(op.image_name)
    space = context.space_data
    if space and getattr(space, "type", "") == "IMAGE_EDITOR":
        return space.image
    node = getattr(getattr(space, "edit_tree", None), "nodes", None)
    if node and node.active and getattr(node.active, "image", None):
        return node.active.image
    return None


class KRA_OT_load(bpy.types.Operator, ImportHelper):
    """Load a Krita document as a texture and keep it in sync"""

    bl_idname = "kra.load"
    bl_label = "Load Krita Document"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".kra"
    filter_glob: StringProperty(default="*.kra", options={"HIDDEN"})

    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    files: CollectionProperty(
        type=bpy.types.OperatorFileListElement, options={"SKIP_SAVE"}
    )

    colorspace: EnumProperty(
        name="Color Space", items=_COLORSPACE_ITEMS, default="AUTO"
    )
    attach_node: BoolProperty(
        name="Add Texture Node",
        description=(
            "Add an Image Texture node to the active material, wired to Base "
            "Color when that input is free"
        ),
        default=True,
    )

    def invoke(self, context, event):
        # Populated already when dropped into the viewport; skip the browser.
        if self.directory and self.files:
            # A drop carries a cursor position but does not change the
            # selection, so without this the texture lands on whatever
            # happened to be active rather than the object under the mouse.
            self._retarget_under_cursor(context, event)
            return self.execute(context)
        return ImportHelper.invoke(self, context, event)

    @staticmethod
    def _retarget_under_cursor(context, event):
        if not (context.area and context.area.type == "VIEW_3D"):
            return
        region = context.region
        rv3d = getattr(context, "region_data", None)
        if region is None or rv3d is None:
            return
        try:
            from bpy_extras import view3d_utils
        except ImportError:
            return

        coord = (event.mouse_region_x, event.mouse_region_y)
        origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
        if origin is None or direction is None:
            return

        depsgraph = context.evaluated_depsgraph_get()
        hit, _loc, _nrm, _idx, obj, _mat = context.scene.ray_cast(
            depsgraph, origin, direction
        )
        if hit and obj is not None:
            for o in context.selected_objects:
                o.select_set(False)
            obj.select_set(True)
            context.view_layer.objects.active = obj

    def _paths(self):
        if self.directory and self.files:
            out = []
            for f in self.files:
                if f.name:
                    out.append(os.path.join(self.directory, f.name))
            if out:
                return out
        return [self.filepath] if self.filepath else []

    def execute(self, context):
        paths = [p for p in self._paths() if p]
        if not paths:
            self.report({"ERROR"}, "No file selected")
            return {"CANCELLED"}

        loaded, skipped = [], []
        for path in paths:
            if not kra.is_kra(path):
                skipped.append(f"{os.path.basename(path)} (not a .kra)")
                continue
            if kra.looks_like_autosave(path):
                skipped.append(f"{os.path.basename(path)} (autosave)")
                continue
            cs = None if self.colorspace == "AUTO" else self.colorspace
            try:
                img = sync.load(path, colorspace=cs)
            except kra.KraError as exc:
                skipped.append(f"{os.path.basename(path)}: {exc}")
                continue
            loaded.append(img)

        for msg in skipped:
            self.report({"WARNING"}, f"Skipped {msg}")

        if not loaded:
            self.report({"ERROR"}, "Nothing could be loaded")
            return {"CANCELLED"}

        statuses = []
        if self.attach_node:
            for img in loaded:
                statuses.append(self._add_node(context, img))

        sync.start_timer()
        names = ", ".join(i.name for i in loaded)
        detail = f" — {statuses[0]}" if len(statuses) == 1 and statuses[0] else ""
        self.report({"INFO"}, f"Loaded {names}{detail}")
        return {"FINISHED"}

    @staticmethod
    def _add_node(context, img, report=None):
        """Put an Image Texture node wherever makes sense for the context.

        Returns a short status string. Re-dropping the same document used to
        look like a no-op: the image datablock was reused and Base Color was
        already linked, so a second, unconnected node was added off-screen
        with nothing to show for it. Now an existing node is reused and made
        active instead, and a missing material is created rather than
        silently bailing.
        """
        tree = None
        space = context.space_data
        if space and getattr(space, "type", "") == "NODE_EDITOR":
            tree = space.edit_tree

        if tree is None:
            obj = context.active_object
            if obj is None:
                return "no object to assign to"
            if obj.type not in {"MESH", "CURVE", "SURFACE", "META", "FONT"}:
                return f"{obj.name} cannot hold a material"

            mat = obj.active_material
            if mat is None:
                # Previously this bailed out, so dropping onto an
                # unmaterialed object appeared to do nothing at all.
                mat = bpy.data.materials.new(f"{obj.name} Krita")
                mat.use_nodes = True
                obj.data.materials.append(mat)
            if not mat.use_nodes:
                mat.use_nodes = True
            tree = mat.node_tree

        if tree is None:
            return "no node tree available"

        existing = next(
            (n for n in tree.nodes
             if n.type == "TEX_IMAGE" and n.image == img),
            None,
        )
        if existing is not None:
            for n in tree.nodes:
                n.select = False
            existing.select = True
            tree.nodes.active = existing
            return f"already in {tree.name}; selected it"

        node = tree.nodes.new("ShaderNodeTexImage")
        node.image = img
        node.label = img.name

        bsdf = next((n for n in tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        linked_to = None
        if bsdf is not None:
            # Stack below any texture nodes already feeding this shader.
            siblings = [
                n for n in tree.nodes
                if n.type == "TEX_IMAGE" and n is not node
            ]
            offset = 320 * len(siblings)
            node.location = (bsdf.location.x - 420, bsdf.location.y - offset)

            socket = bsdf.inputs.get("Base Color")
            data_map = img.colorspace_settings.name == "Non-Color"
            if socket is not None and not socket.is_linked and not data_map:
                tree.links.new(node.outputs["Color"], socket)
                linked_to = "Base Color"
        else:
            node.location = (0, 0)

        for n in tree.nodes:
            n.select = False
        node.select = True
        tree.nodes.active = node

        if linked_to:
            return f"wired to {linked_to}"
        return "node added (connect it manually)"


class KRA_FH_import(bpy.types.FileHandler):
    """Drag-and-drop support for .kra files."""

    bl_idname = "KRA_FH_import"
    bl_label = "Krita Document"
    bl_import_operator = "kra.load"
    bl_file_extensions = ".kra"

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type in {
            "VIEW_3D",
            "IMAGE_EDITOR",
            "NODE_EDITOR",
        }


class KRA_OT_reload(bpy.types.Operator):
    """Re-extract this Krita document now"""

    bl_idname = "kra.reload"
    bl_label = "Reload from .kra"
    bl_options = {"REGISTER"}

    image_name: StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        img = _image_from_ctx(self, context)
        if not sync.is_tracked(img):
            self.report({"ERROR"}, "No .kra-backed image in context")
            return {"CANCELLED"}
        changed, msg = sync.refresh(img, force=True)
        if msg:
            self.report({"ERROR"}, msg)
            return {"CANCELLED"}
        sync._redraw()
        self.report({"INFO"}, f"Reloaded {img.name}" if changed else "Already current")
        return {"FINISHED"}


class KRA_OT_reload_all(bpy.types.Operator):
    """Re-extract every Krita-backed image"""

    bl_idname = "kra.reload_all"
    bl_label = "Reload All"
    bl_options = {"REGISTER"}

    def execute(self, context):
        images = sync.tracked_images()
        if not images:
            self.report({"WARNING"}, "No .kra-backed images in this file")
            return {"CANCELLED"}
        changed, errors = sync.refresh_all(force=True)
        for name, msg in errors:
            self.report({"WARNING"}, f"{name}: {msg}")
        self.report({"INFO"}, f"Reloaded {changed} of {len(images)}")
        return {"FINISHED"}


class KRA_OT_open_in_krita(bpy.types.Operator):
    """Open the source document in Krita"""

    bl_idname = "kra.open_in_krita"
    bl_label = "Open in Krita"

    image_name: StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        img = _image_from_ctx(self, context)
        if not sync.is_tracked(img):
            self.report({"ERROR"}, "No .kra-backed image in context")
            return {"CANCELLED"}

        path = img["kra_path"]
        if not os.path.exists(path):
            self.report({"ERROR"}, f"Missing file: {path}")
            return {"CANCELLED"}

        p = sync.prefs()
        exe = (p.krita_path.strip() if p and p.krita_path else "") or shutil.which("krita")
        if not exe:
            self.report(
                {"ERROR"},
                "Krita executable not found. Set it in the add-on preferences.",
            )
            return {"CANCELLED"}

        try:
            subprocess.Popen([exe, path], start_new_session=True)
        except OSError as exc:
            self.report({"ERROR"}, f"Could not launch Krita: {exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Opening {os.path.basename(path)} in Krita")
        return {"FINISHED"}


class KRA_OT_untrack(bpy.types.Operator):
    """Stop syncing this image, keeping the last extracted pixels"""

    bl_idname = "kra.untrack"
    bl_label = "Stop Syncing"
    bl_options = {"REGISTER", "UNDO"}

    image_name: StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        img = _image_from_ctx(self, context)
        if not sync.is_tracked(img):
            self.report({"ERROR"}, "No .kra-backed image in context")
            return {"CANCELLED"}
        for key in ("kra_path", "kra_sig", "kra_auto", "kra_entry", "kra_error"):
            img.pop(key, None)
        sync._redraw()
        self.report({"INFO"}, f"{img.name} no longer syncs")
        return {"FINISHED"}


class KRA_OT_add_reference(bpy.types.Operator, ImportHelper):
    """Add a Krita document as a reference image empty

    Blender's own Add Reference Image browser filters to file types its
    image loader recognises, so .kra never appears in it. This is the same
    thing with a .kra filter.
    """

    bl_idname = "kra.add_reference"
    bl_label = "Krita Reference Image"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".kra"
    filter_glob: StringProperty(default="*.kra", options={"HIDDEN"})
    directory: StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    files: CollectionProperty(
        type=bpy.types.OperatorFileListElement, options={"SKIP_SAVE"}
    )

    colorspace: EnumProperty(
        name="Color Space", items=_COLORSPACE_ITEMS, default="sRGB"
    )
    align_to_view: BoolProperty(
        name="Align to View",
        description="Orient the empty to face the current view",
        default=True,
    )

    def invoke(self, context, event):
        if self.directory and self.files:
            return self.execute(context)
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        paths = []
        if self.directory and self.files:
            paths = [os.path.join(self.directory, f.name)
                     for f in self.files if f.name]
        elif self.filepath:
            paths = [self.filepath]
        paths = [p for p in paths if kra.is_kra(p)
                 and not kra.looks_like_autosave(p)]
        if not paths:
            self.report({"ERROR"}, "Select a .kra file")
            return {"CANCELLED"}

        created = []
        for path in paths:
            try:
                cs = None if self.colorspace == "AUTO" else self.colorspace
                img = sync.load(path, colorspace=cs)
            except kra.KraError as exc:
                self.report({"WARNING"}, f"{os.path.basename(path)}: {exc}")
                continue

            empty = bpy.data.objects.new(os.path.basename(path), None)
            empty.empty_display_type = "IMAGE"
            empty.data = img
            context.collection.objects.link(empty)
            empty.location = context.scene.cursor.location
            if self.align_to_view and context.space_data and getattr(
                context.space_data, "region_3d", None
            ):
                empty.rotation_euler = (
                    context.space_data.region_3d.view_rotation.to_euler()
                )
            created.append(empty)

        if not created:
            return {"CANCELLED"}

        for obj in context.selected_objects:
            obj.select_set(False)
        for obj in created:
            obj.select_set(True)
        context.view_layer.objects.active = created[-1]
        sync.start_timer()
        self.report({"INFO"}, f"Added {len(created)} reference image(s)")
        return {"FINISHED"}


class KRA_OT_load_layer(bpy.types.Operator):
    """Extract one layer or group of a Krita document as its own image"""

    bl_idname = "kra.load_layer"
    bl_label = "Load Layer"
    bl_options = {"REGISTER", "UNDO"}

    kra_path: StringProperty(options={"SKIP_SAVE"})
    layer_key: StringProperty(options={"SKIP_SAVE"})
    add_node: BoolProperty(
        name="Add Texture Node",
        description="Also add an Image Texture node for this layer",
        default=False,
    )

    def execute(self, context):
        if not (self.kra_path and self.layer_key):
            self.report({"ERROR"}, "No layer specified")
            return {"CANCELLED"}
        try:
            entry = sync.layer_catalog(self.kra_path)
        except kra.KraError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        node = sync.find_layer(entry["tree"], self.layer_key)
        if node is None:
            self.report({"ERROR"}, "That layer is no longer in the document")
            return {"CANCELLED"}

        try:
            img = sync.load_layer(self.kra_path, node)
        except (kra.KraError, klayers.LayerError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        status = ""
        if self.add_node:
            status = KRA_OT_load._add_node(context, img) or ""
        sync.start_timer()
        sync._redraw()
        self.report(
            {"INFO"},
            f"Loaded layer {node['name']!r}" + (f" — {status}" if status else ""),
        )
        return {"FINISHED"}


class KRA_OT_load_all_layers(bpy.types.Operator):
    """Extract every visible paint layer and group of a document"""

    bl_idname = "kra.load_all_layers"
    bl_label = "Load All Visible Layers"
    bl_options = {"REGISTER", "UNDO"}

    kra_path: StringProperty(options={"SKIP_SAVE"})
    groups_only: BoolProperty(
        name="Groups Only",
        description=(
            "Load each top-level group flattened, instead of every "
            "individual layer"
        ),
        default=False,
    )

    def execute(self, context):
        try:
            entry = sync.layer_catalog(self.kra_path, force=True)
        except kra.KraError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        if self.groups_only:
            wanted = [n for n in entry["tree"] if n["visible"] and n["children"]]
        else:
            wanted = [
                n for n in kra.flatten_tree(entry["tree"])
                if n["visible"] and (n["children"] or n["filename"])
            ]

        loaded, failed = 0, []
        for node in wanted:
            try:
                sync.load_layer(self.kra_path, node)
                loaded += 1
            except (kra.KraError, klayers.LayerError) as exc:
                failed.append(f"{node['name']}: {exc}")

        for msg in failed[:4]:
            self.report({"WARNING"}, msg)
        if not loaded:
            self.report({"ERROR"}, "No layers could be extracted")
            return {"CANCELLED"}
        sync.start_timer()
        sync._redraw()
        self.report({"INFO"}, f"Loaded {loaded} layer(s)")
        return {"FINISHED"}


class KRA_OT_refresh_catalog(bpy.types.Operator):
    """Re-read the layer list from disk, picking up newly added layers"""

    bl_idname = "kra.refresh_catalog"
    bl_label = "Rescan Layers"

    kra_path: StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        paths = [self.kra_path] if self.kra_path else sorted(
            {i["kra_path"] for i in sync.tracked_images()}
        )
        found = 0
        for path in paths:
            try:
                entry = sync.layer_catalog(path, force=True)
            except kra.KraError as exc:
                self.report({"WARNING"}, f"{os.path.basename(path)}: {exc}")
                continue
            found += len(kra.flatten_tree(entry["tree"]))
        sync._redraw()
        self.report({"INFO"}, f"{found} layer(s) across {len(paths)} document(s)")
        return {"FINISHED"}


class KRA_OT_clear_cache(bpy.types.Operator):
    """Delete extracted PNGs, then re-extract images used in this file"""

    bl_idname = "kra.clear_cache"
    bl_label = "Clear Cache"

    def execute(self, context):
        path = sync.cache_dir()
        removed = 0
        for name in os.listdir(path):
            if not name.endswith((".png", ".png.part")):
                continue
            try:
                os.unlink(os.path.join(path, name))
                removed += 1
            except OSError:
                pass
        sync.refresh_all(force=True)
        self.report({"INFO"}, f"Removed {removed} cached file(s)")
        return {"FINISHED"}


classes = (
    KRA_OT_load,
    KRA_FH_import,
    KRA_OT_reload,
    KRA_OT_reload_all,
    KRA_OT_open_in_krita,
    KRA_OT_untrack,
    KRA_OT_add_reference,
    KRA_OT_load_layer,
    KRA_OT_load_all_layers,
    KRA_OT_refresh_catalog,
    KRA_OT_clear_cache,
)


def menu_add_reference(self, context):
    self.layout.operator(
        "kra.add_reference", text="Krita Reference (.kra)", icon="FILE_IMAGE"
    )


def menu_add_image(self, context):
    self.layout.operator(
        "kra.load", text="Krita Texture (.kra)", icon="FILE_IMAGE"
    )


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    # Put .kra alongside Blender's own Add > Image entries, since its
    # Reference/Background browsers cannot show .kra at all.
    menu = getattr(bpy.types, "VIEW3D_MT_image_add", None)
    if menu is not None:
        menu.append(menu_add_reference)


def unregister():
    menu = getattr(bpy.types, "VIEW3D_MT_image_add", None)
    if menu is not None:
        menu.remove(menu_add_reference)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
