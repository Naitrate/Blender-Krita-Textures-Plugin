"""Krita Textures — use layered .kra documents as Blender textures.

A .kra is a ZIP archive holding a full-resolution flattened composite
(mergedimage.png) alongside the layer data. We extract that composite into a
cache directory, load it as a normal image datablock, and poll the .kra's
mtime so saving in Krita updates the texture in Blender.
"""

import bpy
from bpy.props import BoolProperty, FloatProperty, StringProperty

from . import ops, sync, ui


class KraTexturesPrefs(bpy.types.AddonPreferences):
    bl_idname = __package__

    auto_reload: BoolProperty(
        name="Auto-Reload",
        description="Watch loaded .kra files and reload them when they change",
        default=True,
    )
    interval: FloatProperty(
        name="Check Every",
        description="Seconds between checks. Only the file timestamp is read, "
                    "so short intervals are inexpensive",
        default=1.0,
        min=0.25,
        max=30.0,
        step=25,
        precision=2,
        subtype="TIME_ABSOLUTE",
    )
    krita_path: StringProperty(
        name="Krita Executable",
        description="Leave blank to find 'krita' on PATH",
        default="",
        subtype="FILE_PATH",
    )

    def draw(self, context):
        layout = self.layout

        col = layout.column(align=True)
        col.prop(self, "auto_reload")
        sub = col.row()
        sub.enabled = self.auto_reload
        sub.prop(self, "interval")

        layout.prop(self, "krita_path")

        box = layout.box()
        box.label(text="Extracted composites are cached here:")
        row = box.row()
        row.enabled = False
        row.label(text=sync.cache_dir())
        box.operator("kra.clear_cache", icon="TRASH")


def register():
    bpy.utils.register_class(KraTexturesPrefs)
    ops.register()
    ui.register()
    sync.register()


def unregister():
    sync.unregister()
    ui.unregister()
    ops.unregister()
    bpy.utils.unregister_class(KraTexturesPrefs)
