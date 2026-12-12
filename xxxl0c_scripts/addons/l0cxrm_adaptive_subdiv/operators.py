"""RM Adaptive Subdivision のオペレータ群。"""

import bpy

from . import apply_shapes
from . import core
from . import display
from .properties import EDGE_LEVEL_ATTR_NAME, EDGE_LEVEL_NONE, LEVEL_ATTR_NAME, sync_node_inputs


def _get_active_mesh_object(context):
    obj = context.active_object
    if obj is None or obj.type != 'MESH':
        return None
    return obj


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
        helper = bpy.data.objects.new(f"{src_obj.name}_RMAdaptiveResult", result.mesh)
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


class L0CxRM_OT_adaptive_generate(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.generate"
    bl_label = "生成 / 更新"
    bl_description = "面属性による可変細分化レベルを適用したメッシュを生成、または更新します"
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
        settings = obj.rm_adaptive_subdiv
        return settings.node_group is not None

    def execute(self, context):
        src_obj = _get_active_mesh_object(context)
        settings = src_obj.rm_adaptive_subdiv
        sync_node_inputs(settings)

        try:
            result = core.build_adaptive_mesh(context, src_obj, settings)
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        for warning in result.warnings:
            self.report({'WARNING'}, warning)

        apply_build_result(context, src_obj, settings, result)

        self.report({'INFO'}, f"'{src_obj.name}' の細分化結果を更新しました")
        return {'FINISHED'}


def _remove_output(src_obj):
    """表示用モディファイアと生成結果を取り除く。複製元のヘルパーなら参照だけ外して True を返す。"""
    settings = src_obj.rm_adaptive_subdiv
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


class L0CxRM_OT_adaptive_apply(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.apply"
    bl_label = "適用（シェイプキーを保持）"
    bl_description = (
        "細分化結果を実際のメッシュに変換し、シェイプキーの形・値・ドライバーを引き継ぎます。"
        "これより上にある有効なモディファイアも一緒に適用しますが、アーマチュアは残します。"
        "適用後は「有効」がオフになります"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        if obj is None or obj.mode != 'OBJECT':
            return False
        if not obj.is_editable or not obj.data.is_editable:
            cls.poll_message_set("リンクされたデータには適用できません")
            return False
        if obj.modifiers.get(display.DISPLAY_MODIFIER_NAME) is None:
            cls.poll_message_set("先に「生成 / 更新」を実行してください")
            return False
        return obj.rm_adaptive_subdiv.node_group is not None

    def execute(self, context):
        from . import live_update

        src_obj = _get_active_mesh_object(context)
        settings = src_obj.rm_adaptive_subdiv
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
        suffix = f"（シェイプキー {key_count} 個を保持）" if key_count else ""
        self.report({'INFO'}, f"'{src_obj.name}' に細分化結果を適用しました{suffix}")
        return {'FINISHED'}


class L0CxRM_OT_adaptive_clear_output(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.clear_output"
    bl_label = "結果を削除"
    bl_description = "生成結果と、それを表示するモディファイアを取り除きます"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        if obj is None:
            return False
        return (
            obj.rm_adaptive_subdiv.output_object is not None
            or obj.modifiers.get(display.DISPLAY_MODIFIER_NAME) is not None
        )

    def execute(self, context):
        if _remove_output(_get_active_mesh_object(context)):
            self.report({'INFO'}, "複製元の生成結果を参照していたため、参照のみ解除しました")
        return {'FINISHED'}


class L0CxRM_OT_adaptive_ensure_attribute(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.ensure_attribute"
    bl_label = "属性を作成"
    bl_description = f"'{LEVEL_ATTR_NAME}' 面属性が無ければ作成し、基準レベルで初期化します"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _get_active_mesh_object(context) is not None

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        mesh = obj.data
        settings = obj.rm_adaptive_subdiv

        attr = mesh.attributes.get(LEVEL_ATTR_NAME)
        if attr is None:
            attr = mesh.attributes.new(name=LEVEL_ATTR_NAME, type='INT', domain='FACE')

        for item in attr.data:
            item.value = settings.base_level

        mesh.update()
        self.report({'INFO'}, f"'{LEVEL_ATTR_NAME}' 属性を初期化しました")
        return {'FINISHED'}


class L0CxRM_OT_adaptive_set_face_level(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.set_face_level"
    bl_label = "選択面にレベルを設定"
    bl_description = (
        "編集モードで選択中の面に subdivision_level 属性を書き込みます"
        "（0 は細分化なし、元メッシュのままになります）"
    )
    bl_options = {'REGISTER', 'UNDO'}

    level: bpy.props.IntProperty(name="レベル", default=1, min=0, max=6)

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.mode == 'EDIT'

    def execute(self, context):
        import bmesh as bmesh_module

        obj = _get_active_mesh_object(context)
        mesh = obj.data

        bm = bmesh_module.from_edit_mesh(mesh)
        layer = bm.faces.layers.int.get(LEVEL_ATTR_NAME)
        if layer is None:
            layer = bm.faces.layers.int.new(LEVEL_ATTR_NAME)

        count = 0
        for face in bm.faces:
            if face.select:
                face[layer] = self.level
                count += 1

        bmesh_module.update_edit_mesh(mesh)
        # プレビューはここでは触らない(編集モードの出入り以外で表示を切り替えない)。
        # 編集モードを抜けた時点で再生成されるよう、再生成待ちにだけ入れておく
        from . import live_update
        live_update.mark_dirty(obj)
        self.report({'INFO'}, f"{count} 面にレベル {self.level} を設定しました")
        return {'FINISHED'}


class L0CxRM_OT_adaptive_set_edge_level(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.set_edge_level"
    bl_label = "選択辺にレベルを設定"
    bl_description = (
        "編集モードで選択中の辺に subdivision_level_edge 属性を書き込み、その辺に沿った"
        "分割を抑えます（0 はその辺を分割しません。-1 で上書きを解除します）。"
        "指定していない隣の面へは、1列ごとに段階的に元の分割へ戻します"
    )
    bl_options = {'REGISTER', 'UNDO'}

    level: bpy.props.IntProperty(name="レベル", default=0, min=EDGE_LEVEL_NONE, max=6)

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.mode == 'EDIT'

    def execute(self, context):
        import bmesh as bmesh_module

        obj = _get_active_mesh_object(context)
        mesh = obj.data

        bm = bmesh_module.from_edit_mesh(mesh)
        layer = bm.edges.layers.int.get(EDGE_LEVEL_ATTR_NAME)
        if layer is None:
            layer = bm.edges.layers.int.new(EDGE_LEVEL_ATTR_NAME)
            # 新規レイヤーは0(=分割しない)で埋まるため、先に全辺を「上書きなし」にする
            for edge in bm.edges:
                edge[layer] = EDGE_LEVEL_NONE

        count = 0
        for edge in bm.edges:
            if edge.select:
                edge[layer] = self.level
                count += 1

        bmesh_module.update_edit_mesh(mesh)
        from . import live_update
        live_update.mark_dirty(obj)
        if self.level == EDGE_LEVEL_NONE:
            self.report({'INFO'}, f"{count} 辺のレベル上書きを解除しました")
        else:
            self.report({'INFO'}, f"{count} 辺にレベル {self.level} を設定しました")
        return {'FINISHED'}


class L0CxRM_OT_adaptive_sync_node_inputs(bpy.types.Operator):
    bl_idname = "l0cxrm_adaptive.sync_node_inputs"
    bl_label = "ノード設定を読み込む"
    bl_description = "細分化ノードグループの入力を読み取り、パネルで設定できるようにします"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = _get_active_mesh_object(context)
        return obj is not None and obj.rm_adaptive_subdiv.node_group is not None

    def execute(self, context):
        obj = _get_active_mesh_object(context)
        sync_node_inputs(obj.rm_adaptive_subdiv)
        return {'FINISHED'}


classes = (
    L0CxRM_OT_adaptive_generate,
    L0CxRM_OT_adaptive_apply,
    L0CxRM_OT_adaptive_sync_node_inputs,
    L0CxRM_OT_adaptive_clear_output,
    L0CxRM_OT_adaptive_ensure_attribute,
    L0CxRM_OT_adaptive_set_face_level,
    L0CxRM_OT_adaptive_set_edge_level,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
