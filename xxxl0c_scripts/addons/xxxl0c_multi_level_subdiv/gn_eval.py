"""既存のGeometry Nodesグループを一時オブジェクトで評価し、確定Meshを取り出すヘルパー。

RM_SubdivisionSurface (4.1+) は改造せずそのまま「各レベル領域の細分化本体」として
流用する方針（SPEC_face_level_subdivision.md 参照）。ソケットはidentifierをハード
コードせず、名前から都度引く（ノードグループの差し替えに耐えるため）。
"""

import bpy
from bpy.app.translations import pgettext_rpt as rpt_

TEMP_COLLECTION_NAME = "xxxL0C_MultiLevelSubdiv_TMP"

# 評価用の一時オブジェクト名の接頭辞。ライブ更新の対象から除外するのに使う
TEMP_OBJECT_PREFIX = "xxxL0C_MultiLevelSubdiv_"

# テンプレートモディファイアから引き継ぐソケット名（既存の縮み補正・クリース・
# スムーズ設定には手を入れないという仕様の非目標を守るため）
_TEMPLATE_SOCKET_NAMES = (
    "Volume",
    "Subdivision",
    "UV",
    "Boundary",
    "Edge Crease",
    "Vertex Crease",
)


def _socket_name_to_identifier(node_group):
    """入力ソケット名 -> identifier の対応表を作る。"""
    mapping = {}
    for item in node_group.interface.items_tree:
        if item.item_type == 'SOCKET' and item.in_out == 'INPUT':
            mapping[item.name] = item.identifier
    return mapping


def _get_temp_collection():
    coll = bpy.data.collections.get(TEMP_COLLECTION_NAME)
    if coll is None:
        coll = bpy.data.collections.new(TEMP_COLLECTION_NAME)
    return coll


def upstream_modifier_count(src_obj):
    """表示用モディファイアより前にあり、実際に評価される前段モディファイアの数を返す。

    表示用モディファイアがまだ付いていない（初回生成前）場合は、付いている
    モディファイアすべてが前段になる。
    """
    from .display import DISPLAY_MODIFIER_NAME

    names = [modifier.name for modifier in src_obj.modifiers]
    boundary = names.index(DISPLAY_MODIFIER_NAME) if DISPLAY_MODIFIER_NAME in names else len(names)
    return boundary, sum(1 for m in list(src_obj.modifiers)[:boundary] if m.show_viewport)


def evaluate_upstream_mesh(context, src_obj):
    """表示用モディファイアより前段のモディファイアだけを適用した Mesh を返す。

    可変細分化の入力を、モディファイアスタック上で自分より前の結果にするためのもの。
    これにより Mirror → 可変細分化 → Subsurf のような順序が意味を持つ
    （後段はもともと表示用モディファイアの出力を受け取るので効いていた）。

    前段に評価されるモディファイアが1つも無ければ None を返す（呼び出し側は
    src_obj.data をそのまま使う）。戻り値の Mesh は呼び出し側が
    bpy.data.meshes.remove() で解放する責任を持つ。
    """
    boundary, active_count = upstream_modifier_count(src_obj)
    if active_count == 0:
        return None

    scene = context.scene
    view_layer = context.view_layer
    temp_coll = _get_temp_collection()

    linked_here = False
    if temp_coll.name not in scene.collection.children:
        scene.collection.children.link(temp_coll)
        linked_here = True

    # モディファイアごと複製し、自分自身と後段を取り除いてから評価する。
    # メッシュは読むだけなので data は共有のままでよい
    temp_obj = src_obj.copy()
    temp_obj.name = TEMP_OBJECT_PREFIX + "UpstreamTMP"
    temp_obj.hide_select = True
    temp_coll.objects.link(temp_obj)

    try:
        for modifier in list(temp_obj.modifiers)[boundary:]:
            temp_obj.modifiers.remove(modifier)
        # 設定ごと複製されるので、このコピーがライブ更新の対象に混ざらないよう切る
        temp_obj.xxxl0c_multi_level_subdiv.enabled = False
        temp_obj.xxxl0c_multi_level_subdiv.live_update = False
        temp_obj.update_tag()
        view_layer.update()
        depsgraph = context.evaluated_depsgraph_get()
        return bpy.data.meshes.new_from_object(temp_obj.evaluated_get(depsgraph))
    finally:
        temp_coll.objects.unlink(temp_obj)
        bpy.data.objects.remove(temp_obj)
        if linked_here:
            scene.collection.children.unlink(temp_coll)


def evaluate_with_node_group(context, mesh, node_group, level, template_modifier=None,
                             socket_overrides=None):
    """meshをnode_groupでlevel分だけ細分化し、確定Meshを返す。

    template_modifier が渡された場合、Volume / Subdivision / UV / Boundary /
    Edge Crease / Vertex Crease の値をそこからコピーして引き継ぐ。
    socket_overrides（{ソケット名: 値}）を渡すと、テンプレートより後に上書きする
    （パネルで設定したノード設定を反映するため）。
    呼び出し側は戻り値のMeshを bpy.data.meshes.remove() で解放する責任を持つ。
    """
    scene = context.scene
    view_layer = context.view_layer

    temp_coll = _get_temp_collection()

    # シーンにリンクされていなければ一時的にリンクする（depsgraph評価にはview layer上にある必要がある）。
    # 注意: collection.hide_viewport = True にすると depsgraph がGeometry Nodesの
    # 再評価をスキップし、未細分化の元メッシュがそのまま返ってきてしまう(実測済みの罠)。
    # そのため非表示にはせず、代わりに選択できないようにするだけに留める。
    linked_here = False
    if temp_coll.name not in scene.collection.children:
        scene.collection.children.link(temp_coll)
        linked_here = True

    temp_obj = bpy.data.objects.new("xxxL0C_MultiLevelSubdiv_EvalTMP", mesh)
    temp_obj.hide_select = True
    temp_coll.objects.link(temp_obj)

    # ソケット設定で失敗しても一時オブジェクトを残さないよう、ここから finally で片付ける
    try:
        modifier = temp_obj.modifiers.new(name="xxxL0C_MultiLevelSubdiv_Eval", type='NODES')
        modifier.node_group = node_group

        # Blender 5.x では入力値へのアクセスは modifier[identifier]（IDProperty）ではなく
        # modifier.properties.inputs.<identifier>.value という新APIになっている
        inputs = modifier.properties.inputs

        # RM_SubdivisionSurface は Viewport / Render、標準ノードのラッパーは Level でレベルを受ける
        mapping = _socket_name_to_identifier(node_group)
        level_ids = [mapping[name] for name in ("Viewport", "Render", "Level") if name in mapping]
        if not level_ids:
            raise RuntimeError(
                rpt_(
                    "Node group '{name}' has no level input (Level, or Viewport / Render)"
                ).format(name=node_group.name)
            )
        for identifier in level_ids:
            getattr(inputs, identifier).value = level
        override_id = mapping.get("Override Simplify Subdivision Limit")
        if override_id is not None:
            getattr(inputs, override_id).value = True

        if template_modifier is not None:
            template_inputs = template_modifier.properties.inputs
            for socket_name in _TEMPLATE_SOCKET_NAMES:
                identifier = mapping.get(socket_name)
                if identifier is None:
                    continue
                try:
                    getattr(inputs, identifier).value = getattr(template_inputs, identifier).value
                except AttributeError:
                    # テンプレート側に同名ソケットが無ければスキップ（別バージョンのノードグループ対策）
                    pass

        for socket_name, value in (socket_overrides or {}).items():
            identifier = _socket_name_to_identifier(node_group).get(socket_name)
            if identifier is None:
                # ノードグループを差し替えて該当ソケットが無くなったケース。
                # 生成自体は続行できるので、気づけるように知らせるだけに留める
                print(
                    rpt_(
                        "[xxxL0C: Multi-level Subdiv] Node group '{name}' has no input socket '{socket}', "
                        "so that setting is ignored"
                    ).format(name=node_group.name, socket=socket_name)
                )
                continue
            try:
                getattr(inputs, identifier).value = value
            except TypeError as exc:
                raise RuntimeError(
                    rpt_(
                        "Could not set '{socket}' of node group '{name}' to '{value}': {error}"
                    ).format(name=node_group.name, socket=socket_name, value=value, error=exc)
                ) from exc

        # modifier.properties.inputs への書き込みは depsgraph の再評価タグを立てないため、
        # 明示的に更新を要求しないと古い(未細分化の)評価結果が返ってくることがある。
        # そうなると境界の頂点数が期待の2倍にならず、縫合が静かに破綻する
        temp_obj.update_tag()

        view_layer.update()
        depsgraph = context.evaluated_depsgraph_get()
        evaluated_obj = temp_obj.evaluated_get(depsgraph)
        result_mesh = bpy.data.meshes.new_from_object(evaluated_obj)

        # レベル1以上なら必ず頂点が増える。増えていないなら評価が反映されていないので、
        # 壊れた縫合結果を静かに作らないようここで止める
        if level > 0 and len(result_mesh.vertices) <= len(mesh.vertices):
            bpy.data.meshes.remove(result_mesh)
            raise RuntimeError(
                rpt_(
                    "Evaluating node group '{name}' at level {level} had no effect (the vertex "
                    "count is still {count})"
                ).format(name=node_group.name, level=level, count=len(mesh.vertices))
            )

        return result_mesh
    finally:
        temp_coll.objects.unlink(temp_obj)
        bpy.data.objects.remove(temp_obj)
        if linked_here:
            scene.collection.children.unlink(temp_coll)
