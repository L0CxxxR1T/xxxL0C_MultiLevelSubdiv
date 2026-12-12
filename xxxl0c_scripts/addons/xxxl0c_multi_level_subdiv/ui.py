"""Multi-level Subdivision のUIパネル。Object PropertiesタブとN パネルの両方に表示する。"""

import bpy
from bpy.app.translations import pgettext_iface as iface_

from . import display
from . import gn_eval
from . import live_update
from .properties import (
    EDGE_LEVEL_ATTR_NAME,
    EDGE_LEVEL_NONE,
    LEVEL_ATTR_NAME,
    find_node_input,
    is_editable_socket,
    node_input_sockets,
    node_inputs_out_of_sync,
    range_property_name,
)


def _draw_node_inputs(layout, settings):
    """細分化ノードグループの入力(レベル以外)を、グループのパネル分けどおりに並べる。"""
    box = layout.box()
    box.label(text="Node Settings")
    box.row().prop(settings, "engine", expand=True)
    if settings.engine == 'NODE_GROUP':
        box.prop(settings, "node_group", text="")
    node_group = settings.node_group
    if node_group is None:
        box.label(text="No node group is set", icon='ERROR')
        return
    if node_inputs_out_of_sync(settings):
        box.operator("xxxl0c_adaptive.sync_node_inputs", icon='FILE_REFRESH')

    current_panel = None
    col = box.column()
    for panel, socket in node_input_sockets(node_group):
        if panel != current_panel:
            current_panel = panel
            col = box.box().column() if panel else box.column()
            if panel:
                col.label(text=panel)
        if not is_editable_socket(socket):
            col.label(text=iface_(
                "{name} (this type cannot be edited in the panel)"
            ).format(name=socket.name))
            continue
        item = find_node_input(settings, socket.name)
        if item is None or not socket.socket_type.startswith(item.socket_type):
            col.label(text=iface_("{name} (not loaded)").format(name=socket.name))
            continue
        # 数値は元ノードと同じ範囲の表示用プロパティで出す(同期前なら範囲なしの置き場)
        if item.socket_type == 'NodeSocketFloat':
            col.prop(item, range_property_name(socket) or "float_value", text=socket.name,
                     slider=getattr(socket, "subtype", "") == 'FACTOR')
        elif item.socket_type == 'NodeSocketInt':
            col.prop(item, range_property_name(socket) or "int_value", text=socket.name)
        elif item.socket_type == 'NodeSocketBool':
            col.prop(item, "bool_value", text=socket.name)
        else:
            col.prop(item, "menu_value", text=socket.name)


def _draw_overlay_settings(layout, settings):
    row = layout.row(align=True)
    row.prop(settings, "level_overlay")
    sub = row.row(align=True)
    sub.enabled = settings.level_overlay
    sub.prop(settings, "level_overlay_opacity", text="")


def _draw_common_settings(layout, obj, settings):
    layout.prop(settings, "enabled")

    col = layout.column()
    col.enabled = settings.enabled
    col.prop(settings, "base_level", text="Base Level")

    attr_row = col.row(align=True)
    has_attr = LEVEL_ATTR_NAME in obj.data.attributes
    if has_attr:
        attr_row.label(text=iface_("Attribute: {name}").format(name=LEVEL_ATTR_NAME))
    else:
        attr_row.label(text="Level attribute not created")
        attr_row.operator("xxxl0c_adaptive.ensure_attribute", text="", icon='ADD')
    if EDGE_LEVEL_ATTR_NAME in obj.data.attributes:
        col.label(text=iface_("Edge Overrides: {name}").format(name=EDGE_LEVEL_ATTR_NAME))

    col.separator()
    _boundary, upstream_count = gn_eval.upstream_modifier_count(obj)
    if upstream_count:
        col.label(text=iface_("Input: result of {count} modifiers above").format(count=upstream_count), icon='MODIFIER')

    out_obj = settings.output_object
    if out_obj is not None and out_obj.name in bpy.data.objects:
        col.label(text=iface_("Result: {count} faces").format(count=len(out_obj.data.polygons)), icon='CHECKMARK')
    else:
        col.label(text="Result: not generated", icon='INFO')

    row = col.row(align=True)
    row.operator("xxxl0c_adaptive.generate", text="Generate / Update", icon='FILE_REFRESH')
    row.operator("xxxl0c_adaptive.clear_output", text="", icon='X')
    col.operator("xxxl0c_adaptive.apply", icon='SHAPEKEY_DATA')

    if obj.mode == 'EDIT':
        col.label(text="Not available in Edit Mode", icon='INFO')

    # 縫合の警告はオペレータのレポートにしか出ず、自動更新経由だと気づけないので
    # 直近のビルドの結果をここに残す
    warnings = live_update.last_warnings(obj)
    if warnings:
        warn_box = col.box()
        warn_box.label(text=iface_("Warnings in the last build: {count}").format(count=len(warnings)), icon='ERROR')
        for warning in warnings[:3]:
            warn_box.label(text=warning)
        if len(warnings) > 3:
            warn_box.label(text="...and more")

    _draw_node_inputs(col, settings)

    box = col.box()
    box.label(text="Stitching")
    box.prop(settings, "stitch_boundary")
    box.prop(settings, "boundary_method", text="Boundary Method")
    box.prop(settings, "triangulate_boundary")
    box.prop(settings, "weld_boundary_uv")
    box.prop(settings, "merge_distance")
    box.prop(settings, "context_skirt_rings")
    box.prop(settings, "transition_buffer_rings")
    smooth_row = box.row()
    smooth_row.prop(settings, "smooth_seam")
    smooth_col = box.column()
    smooth_col.enabled = settings.smooth_seam
    smooth_col.prop(settings, "smooth_seam_rings")
    smooth_col.prop(settings, "smooth_seam_factor")

    box2 = col.box()
    box2.label(text="Display")
    box2.prop(settings, "follow_deformation")
    deform_row = box2.row()
    deform_row.enabled = settings.follow_deformation
    deform_row.prop(settings, "deform_level")
    # アーマチュアが後段にあると、頂点グループの無い生成結果を変形しようとして効かない
    names = [modifier.name for modifier in obj.modifiers]
    if display.DISPLAY_MODIFIER_NAME in names:
        after = list(obj.modifiers)[names.index(display.DISPLAY_MODIFIER_NAME) + 1:]
        if any(modifier.type == 'ARMATURE' for modifier in after):
            box2.label(text="Place Armature modifiers above this modifier", icon='ERROR')
    box2.prop(settings, "edit_preview")
    preview_row = box2.row()
    preview_row.enabled = settings.edit_preview
    preview_row.label(text=iface_(
        "Shown at base level {level} while editing"
    ).format(level=display.current_preview_level(obj)))
    _draw_overlay_settings(box2, settings)

    box3 = col.box()
    box3.label(text="Live Update")
    box3.prop(settings, "live_update")


class XXXL0C_PT_multi_level_subdiv_object(bpy.types.Panel):
    bl_idname = "XXXL0C_PT_multi_level_subdiv_object"
    bl_label = "[xxxL0C] Multi-level Subdivision"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "object"

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def draw(self, context):
        obj = context.active_object
        settings = obj.xxxl0c_multi_level_subdiv
        _draw_common_settings(self.layout, obj, settings)


class XXXL0C_PT_multi_level_subdiv_modifier(bpy.types.Panel):
    """モディファイアタブにも同じ設定を出す。

    表示用の Geometry Nodes モディファイア自体は内部用で、入力はすべて
    Python から制御している(モディファイアUIからは隠してある)。他の
    生成系モディファイアと同じ画面で設定をいじれるように、このパネルを置く。
    """

    bl_idname = "XXXL0C_PT_multi_level_subdiv_modifier"
    bl_label = "[xxxL0C] Multi-level Subdivision"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "modifier"

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def draw(self, context):
        obj = context.active_object
        _draw_common_settings(self.layout, obj, obj.xxxl0c_multi_level_subdiv)


class XXXL0C_PT_multi_level_subdiv_view3d(bpy.types.Panel):
    bl_idname = "XXXL0C_PT_multi_level_subdiv_view3d"
    bl_label = "[xxxL0C] Multi-level Subdivision"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "xxxL0C"

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def draw(self, context):
        obj = context.active_object
        settings = obj.xxxl0c_multi_level_subdiv
        layout = self.layout

        if obj.mode == 'EDIT':
            layout.label(text="Set level on selected faces:")
            row = layout.row(align=True)
            for level in (0, 1, 2, 3):
                op = row.operator("xxxl0c_adaptive.set_face_level", text=str(level))
                op.level = level
            layout.label(text="0 keeps the original face")
            layout.label(text="Limit subdivision along selected edges:")
            row = layout.row(align=True)
            for level in (0, 1, 2):
                op = row.operator("xxxl0c_adaptive.set_edge_level", text=str(level))
                op.level = level
            op = row.operator("xxxl0c_adaptive.set_edge_level", text="Clear")
            op.level = EDGE_LEVEL_NONE
            layout.label(text="Neighbors blend back gradually")
            layout.prop(settings, "edit_preview")
            if settings.enabled:
                _draw_overlay_settings(layout, settings)
            else:
                layout.label(text="Enable to show levels as colors", icon='INFO')
            return

        layout.prop(settings, "enabled")
        col = layout.column()
        col.enabled = settings.enabled
        col.operator("xxxl0c_adaptive.generate", text="Generate / Update", icon='FILE_REFRESH')
        col.operator("xxxl0c_adaptive.apply", icon='SHAPEKEY_DATA')


classes = (
    XXXL0C_PT_multi_level_subdiv_object,
    XXXL0C_PT_multi_level_subdiv_modifier,
    XXXL0C_PT_multi_level_subdiv_view3d,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
