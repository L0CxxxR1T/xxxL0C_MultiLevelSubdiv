"""Multi-level Subdivision のオペレータ群。"""

import bmesh
import bpy
from bpy.app.translations import pgettext_rpt as rpt_

from . import apply_shapes
from . import core
from . import display
from .properties import (
    EDGE_LEVEL_ATTR_NAME,
    EDGE_LEVEL_NONE,
    LEVEL_ATTR_NAME,
    LEVEL_NONE,
    sync_node_inputs,
)


def _get_active_mesh_object(context):
    obj = context.active_object
    if obj is None or obj.type != 'MESH':
        return None
    return obj


def _ensure_int_layer(elements, name, unset):
    """BMesh の面または辺の Int レイヤーを取得する。無ければ全要素を unset の値にして作る。

    新規レイヤーは0(=細分化しない)で埋まるため、そのままだと触っていない要素まで
    細分化されなくなる。
    """
    layer = elements.layers.int.get(name)
    if layer is None:
        layer = elements.layers.int.new(name)
        for element in elements:
            element[layer] = unset
    return layer


def apply_build_result(context, src_obj, settings, result):
    """BuildResultを、元オブジェクトの見た目として反映する。

    生成結果はコレクションに属さないヘルパーオブジェクトが保持し、元オブジェクトには
    それを表示するGeometry Nodesモディファイアを付ける(display.py参照)。これにより
    3Dビュー・アウトライナー上は1オブジェクトのままになり、編集モードでは
    元のケージメッシュだけが見える。

    手動の「生成 / 更新」オペレータと、live_update.pyのライブ更新の両方から
    呼ばれる共通処理。戻り値は結果を保持するヘルパーオブジェクト。
    """
    helper = settings.output_object
    if helper is not None and display.helper_is_foreign(src_obj, helper):
        # このオブジェクトは複製された側。複製元のヘルパーを奪わずに自分のを作る
        helper = None
    if helper is None or helper.name not in bpy.data.objects:
        helper = bpy.data.objects.new(f"{src_obj.name}_MultiLevelResult", result.mesh)
        settings.output_object = helper
    else:
        old_mesh = helper.data
        helper.data = result.mesh
        if old_mesh.users == 0:
            bpy.data.meshes.remove(old_mesh)

    # 旧方式(可視オブジェクトとして別途置く)で作られたものからの移行も兼ねて、
    # 毎回コレクションから外して非表示のヘルパーに揃える
    display.unlink_from_all_collections(helper)
    display.mark_helper_owner(helper, src_obj)

    # Object Info を ORIGINAL(対象のローカル座標をそのまま使う)で読むため、
    # ヘルパー側のトランスフォームは単位行列にしておく
    helper.matrix_world.identity()

    helper.data.materials.clear()
    for mat in src_obj.data.materials:
        helper.data.materials.append(mat)

    # bmesh を経由した結果メッシュには、重みは残るが頂点グループの名前が残らない。
    # 名前が無いとモディファイアの適用時に元オブジェクトの頂点グループへ書き戻されないので、
    # 元と同じ順(重みが指す番号の順)で付け直す
    if not helper.vertex_groups:
        for group in src_obj.vertex_groups:
            helper.vertex_groups.new(name=group.name)

    # 編集モードのプレビューで同じ細分化グループを使うため、表示用モディファイアへ渡す
    display.ensure_display_modifier(src_obj, helper, settings.node_group)

    # ライブ更新側にビルド済みとして記録しておく。これが無いと、この書き戻しが
    # 誘発した depsgraph 更新でそのまま dirty になり、直後にもう一度フル再生成が走る
    # (live_update は operators を import しているため循環を避けて遅延import)
    from . import live_update
    live_update.note_built(src_obj, result.warnings)
    return helper


class XXXL0C_OT_adaptive_generate(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.generate"
    bl_label = "Generate / Update"
    bl_description = "Generate or update the mesh subdivided with per-face levels"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        if obj is None:
            return False
        # 編集モード中は mesh.attributes が編集内容と同期しておらず(実測では空)、
        # 全面が基準レベルへフォールバックした結果を作ってしまうため実行させない
        if obj.mode == 'EDIT':
            return False
        settings = obj.xxxl0c_multi_level_subdiv
        return settings.node_group is not None

    def execute(self, context):
        src_obj = _get_active_mesh_object(context)
        settings = src_obj.xxxl0c_multi_level_subdiv
        sync_node_inputs(settings)

        try:
            result = core.build_adaptive_mesh(context, src_obj, settings)
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        for warning in result.warnings:
            self.report({'WARNING'}, warning)

        apply_build_result(context, src_obj, settings, result)

        self.report({'INFO'}, rpt_("Updated the subdivision result of '{name}'").format(name=src_obj.name))
        return {'FINISHED'}


def _remove_output(src_obj):
    """表示用モディファイアと生成結果を取り除く。複製元のヘルパーなら参照だけ外して True を返す。"""
    settings = src_obj.xxxl0c_multi_level_subdiv
    display.remove_display_modifier(src_obj)

    helper = settings.output_object
    foreign = False
    if helper is not None and helper.name in bpy.data.objects:
        foreign = display.helper_is_foreign(src_obj, helper)
        if not foreign:
            mesh = helper.data
            bpy.data.objects.remove(helper)
            if mesh is not None and mesh.users == 0:
                bpy.data.meshes.remove(mesh)

    settings.output_object = None
    return foreign


class XXXL0C_OT_adaptive_apply(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.apply"
    bl_label = "Apply (Keep Shape Keys)"
    bl_description = (
        "Convert the result to a real mesh and keep the shapes, values and drivers of "
        "shape keys. Enabled modifiers above are applied as well, except Armature. "
        "Multi-level subdivision is turned off on the object afterwards"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        if obj is None or obj.mode != 'OBJECT':
            return False
        if not obj.is_editable or not obj.data.is_editable:
            cls.poll_message_set(rpt_("Cannot apply to linked data"))
            return False
        if obj.modifiers.get(display.DISPLAY_MODIFIER_NAME) is None:
            cls.poll_message_set(rpt_("Run Generate / Update first"))
            return False
        return obj.xxxl0c_multi_level_subdiv.node_group is not None

    def execute(self, context):
        from . import live_update

        src_obj = _get_active_mesh_object(context)
        settings = src_obj.xxxl0c_multi_level_subdiv
        sync_node_inputs(settings)

        with live_update.suspend_handler():
            try:
                warnings, key_count = apply_shapes.apply_with_shape_keys(context, src_obj, settings)
            except RuntimeError as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            # 有効なままだと、次に編集モードを抜けたとき適用済みのメッシュがもう一度細分化される
            settings.enabled = False
            _remove_output(src_obj)
        live_update.forget(src_obj)

        for warning in warnings:
            self.report({'WARNING'}, warning)
        suffix = rpt_(" ({count} shape keys kept)").format(count=key_count) if key_count else ""
        self.report({'INFO'}, rpt_(
            "Applied the subdivision result to '{name}'{suffix}"
        ).format(name=src_obj.name, suffix=suffix))
        return {'FINISHED'}


class XXXL0C_OT_adaptive_clear_output(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.clear_output"
    bl_label = "Clear Result"
    bl_description = "Remove the generated result and the modifier that shows it"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        if obj is None:
            return False
        return (
            obj.xxxl0c_multi_level_subdiv.output_object is not None
            or obj.modifiers.get(display.DISPLAY_MODIFIER_NAME) is not None
        )

    def execute(self, context):
        if _remove_output(_get_active_mesh_object(context)):
            self.report({'INFO'}, rpt_(
                "The result belongs to the object this one was duplicated from, so only the "
                "reference was removed"
            ))
        return {'FINISHED'}


class XXXL0C_OT_adaptive_ensure_attribute(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.ensure_attribute"
    bl_label = "Create Attribute"
    bl_description = (
        "Create the subdivision_level face attribute. All faces use the base level "
        "until you set their levels"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _get_active_mesh_object(context) is not None

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        mesh = obj.data

        if LEVEL_ATTR_NAME in mesh.attributes:
            self.report({'INFO'}, rpt_("The '{name}' attribute already exists").format(name=LEVEL_ATTR_NAME))
            return {'CANCELLED'}

        if obj.mode == 'EDIT':
            bm = bmesh.from_edit_mesh(mesh)
            _ensure_int_layer(bm.faces, LEVEL_ATTR_NAME, LEVEL_NONE)
            bmesh.update_edit_mesh(mesh)
        else:
            attr = mesh.attributes.new(name=LEVEL_ATTR_NAME, type='INT', domain='FACE')
            attr.data.foreach_set("value", [LEVEL_NONE] * len(attr.data))
            mesh.update()
        self.report({'INFO'}, rpt_("Created the '{name}' attribute").format(name=LEVEL_ATTR_NAME))
        return {'FINISHED'}


class XXXL0C_OT_adaptive_set_face_level(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.set_face_level"
    bl_label = "Set Level on Selected Faces"
    bl_description = (
        "Write the level to the subdivision_level attribute of the selected faces. 0 "
        "keeps the original face"
    )
    bl_options = {'REGISTER', 'UNDO'}

    level: bpy.props.IntProperty(name="Level", default=1, min=0, max=6)

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.mode == 'EDIT'

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        mesh = obj.data

        bm = bmesh.from_edit_mesh(mesh)
        layer = _ensure_int_layer(bm.faces, LEVEL_ATTR_NAME, LEVEL_NONE)

        count = 0
        for face in bm.faces:
            if face.select:
                face[layer] = self.level
                count += 1

        bmesh.update_edit_mesh(mesh)
        # プレビューはここでは触らない(編集モードの出入り以外で表示を切り替えない)。
        # 編集モードを抜けた時点で再生成されるよう、再生成待ちにだけ入れておく
        from . import live_update
        live_update.mark_dirty(obj)
        self.report({'INFO'}, rpt_(
            "Set level {level} on {count} faces"
        ).format(count=count, level=self.level))
        return {'FINISHED'}


class XXXL0C_OT_adaptive_set_edge_level(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.set_edge_level"
    bl_label = "Set Level on Selected Edges"
    bl_description = (
        "Write the level to the subdivision_level_edge attribute of the selected edges "
        "to limit subdivision along them. 0 keeps the edge undivided and -1 clears the "
        "override. Neighboring faces return to normal step by step"
    )
    bl_options = {'REGISTER', 'UNDO'}

    level: bpy.props.IntProperty(name="Level", default=0, min=EDGE_LEVEL_NONE, max=6)

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.mode == 'EDIT'

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        mesh = obj.data

        bm = bmesh.from_edit_mesh(mesh)
        layer = _ensure_int_layer(bm.edges, EDGE_LEVEL_ATTR_NAME, EDGE_LEVEL_NONE)

        count = 0
        for edge in bm.edges:
            if edge.select:
                edge[layer] = self.level
                count += 1

        bmesh.update_edit_mesh(mesh)
        from . import live_update
        live_update.mark_dirty(obj)
        if self.level == EDGE_LEVEL_NONE:
            self.report({'INFO'}, rpt_("Cleared the level override on {count} edges").format(count=count))
        else:
            self.report({'INFO'}, rpt_(
                "Set level {level} on {count} edges"
            ).format(count=count, level=self.level))
        return {'FINISHED'}


class XXXL0C_OT_adaptive_sync_node_inputs(bpy.types.Operator):
    bl_idname = "xxxl0c_adaptive.sync_node_inputs"
    bl_label = "Load Node Settings"
    bl_description = "Read the inputs of the subdivision node group so that they can be edited in the panel"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.xxxl0c_multi_level_subdiv.node_group is not None

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        sync_node_inputs(obj.xxxl0c_multi_level_subdiv)
        return {'FINISHED'}


classes = (
    XXXL0C_OT_adaptive_generate,
    XXXL0C_OT_adaptive_apply,
    XXXL0C_OT_adaptive_sync_node_inputs,
    XXXL0C_OT_adaptive_clear_output,
    XXXL0C_OT_adaptive_ensure_attribute,
    XXXL0C_OT_adaptive_set_face_level,
    XXXL0C_OT_adaptive_set_edge_level,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
