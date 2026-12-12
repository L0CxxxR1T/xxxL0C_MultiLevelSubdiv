"""生成結果を「元オブジェクト自身の見た目」として表示するための仕組み。

他の生成系モディファイアと同じ使い勝手(1オブジェクトで完結する)にするため、
以下の構成を取る。

- 生成結果は「ヘルパーオブジェクト」が保持する。このオブジェクトはどのコレクションにも
  リンクしないため、アウトライナー(ビューレイヤー)にも3Dビューにも一切現れない。
  モディファイアからの参照があるのでユーザー数1として扱われ、保存・再読込でも
  消えないことを実測で確認済み
- 元オブジェクトには Geometry Nodes モディファイアを1つ追加し、オブジェクトモードでは
  ヘルパーのジオメトリ(=可変レベルの生成結果)を出力する
- 編集モード中は生成結果を作り直さない(モードを抜けてから再生成する)ため、代わりに
  ケージをそのまま基準レベルで細分化したプレビューを表示する。
  切り替えは Switch ノードの Bool 入力で行い、その値は sync_edit_preview() が
  オブジェクトのモードに応じて書き込む(Geometry Nodes 側には編集モードかどうかを
  判定する手段が無いため)。書き込むのは編集モードを出入りした瞬間だけで、
  編集中にレベル属性をいじっても表示は動かさない

Object Info ノードは、リンクされていないオブジェクトでも正しくジオメトリを
読み出せることを実測で確認済み(hide_viewport/hide_set/除外コレクションでも同様)。
"""

import bpy
from bpy.app.translations import pgettext_rpt as rpt_

from .deform_bind import (
    BIND_A,
    BIND_B,
    BIND_C,
    BIND_COUNT,
    BIND_OFFSET,
    BIND_PREFIX,
    BIND_WEIGHTS,
    has_binding,
)
from .properties import (
    get_menu_socket_default,
    is_editable_socket,
    node_input_overrides,
    node_input_sockets,
)

DISPLAY_NODE_GROUP_NAME = "xxxL0C_MultiLevelSubdiv_Display"
DISPLAY_MODIFIER_NAME = "[xxxL0C] Multi-level Subdivision"

_OBJECT_SOCKET_NAME = "Result Object"
_EDIT_PREVIEW_SOCKET_NAME = "Edit Preview"
_PREVIEW_LEVEL_SOCKET_NAME = "Preview Level"
_FOLLOW_SOCKET_NAME = "Follow Deformation"
_DEFORM_LEVEL_SOCKET_NAME = "Deform Level"

_REQUIRED_INPUT_NAMES = (
    "Geometry",
    _OBJECT_SOCKET_NAME,
    _EDIT_PREVIEW_SOCKET_NAME,
    _PREVIEW_LEVEL_SOCKET_NAME,
    _FOLLOW_SOCKET_NAME,
    _DEFORM_LEVEL_SOCKET_NAME,
)

_PREVIEW_SUBDIV_NODE_LABEL = "Edit Preview Subdivision"

# ヘルパーに持ち主(オブジェクト名)を記録するキー。オブジェクトを複製すると
# xxxl0c_multi_level_subdiv.output_object も表示用モディファイアの参照もコピーされ、
# 複製元と複製先が1つのヘルパーを取り合ってしまうため、その検出に使う
_HELPER_OWNER_KEY = "_xxxl0c_owner"

# 旧バージョンが使っていた表示用モディファイア名。残っていると入力ジオメトリを
# 横取りして二重に細分化されるため、見つけ次第取り除く
_LEGACY_MODIFIER_NAMES = ("RM Adaptive Subdivision", "[L0CxRM] Adaptive Subdivision")

# 編集プレビューを有効にしたオブジェクト名。モードを抜けたときに確実に戻せるよう覚えておく
_preview_synced_names = set()


def _display_group_name(subdiv_group):
    """表示用グループ名。細分化グループを内部に埋め込むため、グループごとに分ける。

    1つの表示用グループを共有すると、別の細分化グループを指定している他の
    オブジェクトと取り合いになるため。
    """
    if subdiv_group is None:
        return DISPLAY_NODE_GROUP_NAME
    return f"{DISPLAY_NODE_GROUP_NAME}_{subdiv_group.name}"


def _input_identifiers(node_group):
    """入力ソケット名 -> identifier の対応表を作る。"""
    return {
        item.name: item.identifier
        for item in node_group.interface.items_tree
        if item.item_type == 'SOCKET' and item.in_out == 'INPUT'
    }


def _switch_sockets(switch_node):
    """Switch ノードの (切り替え, False側, True側) 入力ソケットを返す。

    Switch ノードは使っていないデータ型のソケットも内部的に持っていて、有効なものだけが
    表に出る。インデックス直指定は型を変えたときに壊れるので enabled なものから取る。
    """
    enabled = [socket for socket in switch_node.inputs if socket.enabled]
    if len(enabled) < 3:
        raise RuntimeError(rpt_("Could not resolve the input sockets of the Switch node"))
    return enabled[0], enabled[1], enabled[2]


def _geometry_output(node):
    socket = node.outputs.get("Geometry")
    if socket is not None:
        return socket
    for socket in node.outputs:
        if socket.type == 'GEOMETRY':
            return socket
    return None


def _geometry_input(node):
    socket = node.inputs.get("Geometry")
    if socket is not None:
        return socket
    for socket in node.inputs:
        if socket.type == 'GEOMETRY':
            return socket
    return None


def _add_preview_subdiv_node(node_group, subdiv_group, level_output):
    """編集プレビュー用に、細分化ノードグループをノードとして埋め込む。

    ノードグループは差し替えられる設計なので、想定しているソケット
    (Geometry / Viewport / Render)が無ければプレビューを諦めて None を返し、
    呼び出し側でケージ素通しにフォールバックする。
    """
    if subdiv_group is None:
        return None

    node = node_group.nodes.new("GeometryNodeGroup")
    node.node_tree = subdiv_group
    node.label = _PREVIEW_SUBDIV_NODE_LABEL
    node.location = (-300, 160)

    geo_in = _geometry_input(node)
    geo_out = _geometry_output(node)
    level_inputs = [
        socket for socket in (
            node.inputs.get("Viewport"), node.inputs.get("Render"), node.inputs.get("Level"),
        ) if socket is not None
    ]

    if geo_in is None or geo_out is None or not level_inputs:
        print(
            rpt_(
                "[xxxL0C: Multi-level Subdiv] Node group '{name}' does not have Geometry and "
                "Level (or Viewport / Render) inputs, so the Edit Mode preview shows only the "
                "cage"
            ).format(name=subdiv_group.name)
        )
        node_group.nodes.remove(node)
        return None

    for socket in level_inputs:
        node_group.links.new(level_output, socket)

    # プレビューはシーンの簡略化設定に引きずられず、指定レベルをそのまま出す
    override_in = node.inputs.get("Override Simplify Subdivision Limit")
    if override_in is not None:
        override_in.default_value = True

    return node


def _expose_node_inputs(node_group, group_input, subdiv_nodes):
    """細分化ノードの入力(レベル以外)を、表示用グループの入力ソケットとして外へ出す。

    編集プレビューと変形のプロキシの両方に同じ入力を繋ぐ。Menu ソケットの選択肢は
    繋ぎ先が持っているため、空の NodeSocketMenu を作って繋ぐだけで細分化グループと
    同じ選択肢になる。値はパネルの設定を sync_edit_preview() が書き込む。
    """
    subdiv_nodes = [node for node in subdiv_nodes if node is not None]
    if not subdiv_nodes:
        return

    subdiv_group = subdiv_nodes[0].node_tree
    for _panel, source in node_input_sockets(subdiv_group):
        if not is_editable_socket(source):
            continue
        targets = [node.inputs.get(source.name) for node in subdiv_nodes]
        if any(target is None for target in targets):
            continue
        socket = node_group.interface.new_socket(
            source.name, in_out='INPUT', socket_type=source.socket_type
        )
        for attr in ("min_value", "max_value", "subtype"):
            if hasattr(source, attr) and hasattr(socket, attr):
                setattr(socket, attr, getattr(source, attr))
        # 選択肢は繋いで初めて確定するので、既定値の設定はリンク後に行う
        for target in targets:
            node_group.links.new(group_input.outputs[source.name], target)
        if source.socket_type == 'NodeSocketMenu':
            default = get_menu_socket_default(subdiv_group, source.name)
        else:
            default = getattr(source, "default_value", None)
        if default is not None:
            try:
                socket.default_value = default
            except (AttributeError, TypeError):
                pass


def _add_deform_follow(node_group, group_input, helper_geometry, proxy):
    """ヘルパーの結果を、変形後のケージから作ったプロキシに合わせて動かすノードを足す。

    proxy は細分化グループを「変形の精度」のレベルで埋め込んだノード(入力のケージを細分化する)。
    バインド(deform_bind)で焼いた3頂点の index・重み・局所座標のずれから位置を組み立て直す。
    計算手順は deform_bind._frame と同じにすること。バインドが無い、プロキシが作れない、または
    プロキシの頂点数がバインドしたときと違う(前段の構成が変わった等)場合は動かさない。
    出力のジオメトリソケットを返す。
    """
    nodes = node_group.nodes
    links = node_group.links
    x = 0

    def node(idname, **props):
        nonlocal x
        n = nodes.new(idname)
        n.location = (x, -600)
        x += 20
        for key, value in props.items():
            setattr(n, key, value)
        return n

    remove = node("GeometryNodeRemoveAttribute")
    remove.inputs["Pattern Mode"].default_value = "Wildcard"
    remove.inputs["Name"].default_value = BIND_PREFIX + "*"
    if proxy is None:
        links.new(helper_geometry, remove.inputs["Geometry"])
        return _geometry_output(remove)
    proxy_geometry = _geometry_output(proxy)

    def named(name, data_type):
        n = node("GeometryNodeInputNamedAttribute", data_type=data_type)
        n.inputs["Name"].default_value = name
        return n

    def sample(value, index):
        n = node("GeometryNodeSampleIndex", data_type='FLOAT_VECTOR', domain='POINT')
        links.new(proxy_geometry, n.inputs["Geometry"])
        links.new(value, n.inputs["Value"])
        links.new(index, n.inputs["Index"])
        return n.outputs["Value"]

    def vmath(operation, a, b=None, scale=None):
        n = node("ShaderNodeVectorMath", operation=operation)
        links.new(a, n.inputs[0])
        if b is not None:
            links.new(b, n.inputs[1])
        if scale is not None:
            links.new(scale, n.inputs["Scale"])
        return n.outputs["Value"] if operation == 'DOT_PRODUCT' else n.outputs["Vector"]

    position = node("GeometryNodeInputPosition").outputs[0]
    normal = node("GeometryNodeInputNormal").outputs[0]
    indices = [named(name, 'INT').outputs["Attribute"] for name in (BIND_A, BIND_B, BIND_C)]
    weights = node("ShaderNodeSeparateXYZ")
    links.new(named(BIND_WEIGHTS, 'FLOAT_VECTOR').outputs["Attribute"], weights.inputs[0])
    offset = node("ShaderNodeSeparateXYZ")
    links.new(named(BIND_OFFSET, 'FLOAT_VECTOR').outputs["Attribute"], offset.inputs[0])

    def weighted(value):
        terms = [
            vmath('SCALE', sample(value, index), scale=weights.outputs[axis])
            for index, axis in zip(indices, range(3))
        ]
        return vmath('ADD', vmath('ADD', terms[0], terms[1]), terms[2])

    corner_a = sample(position, indices[0])
    corner_b = sample(position, indices[1])
    origin = weighted(position)
    frame_normal = vmath('NORMALIZE', weighted(normal))
    edge = vmath('SUBTRACT', corner_b, corner_a)
    along = vmath('DOT_PRODUCT', frame_normal, edge)
    tangent = vmath('NORMALIZE', vmath('SUBTRACT', edge, vmath('SCALE', frame_normal, scale=along)))
    bitangent = vmath('CROSS_PRODUCT', frame_normal, tangent)
    moved = vmath('ADD', origin, vmath('SCALE', tangent, scale=offset.outputs[0]))
    moved = vmath('ADD', moved, vmath('SCALE', bitangent, scale=offset.outputs[1]))
    moved = vmath('ADD', moved, vmath('SCALE', frame_normal, scale=offset.outputs[2]))

    domain_size = node("GeometryNodeAttributeDomainSize", component='MESH')
    links.new(proxy_geometry, domain_size.inputs[0])
    count = named(BIND_COUNT, 'INT')
    compare = node("FunctionNodeCompare", data_type='INT', operation='EQUAL')
    links.new(count.outputs["Attribute"], compare.inputs["A"])
    links.new(domain_size.outputs["Point Count"], compare.inputs["B"])
    bound = node("FunctionNodeBooleanMath", operation='AND')
    links.new(count.outputs["Exists"], bound.inputs[0])
    links.new(compare.outputs["Result"], bound.inputs[1])

    set_position = node("GeometryNodeSetPosition")
    links.new(helper_geometry, set_position.inputs["Geometry"])
    links.new(bound.outputs[0], set_position.inputs["Selection"])
    links.new(moved, set_position.inputs["Position"])

    # 追従しないときはプロキシを作らずに済むよう、Switch で枝ごと切る
    switch = node("GeometryNodeSwitch", input_type='GEOMETRY')
    switch_in, false_in, true_in = _switch_sockets(switch)
    links.new(group_input.outputs[_FOLLOW_SOCKET_NAME], switch_in)
    links.new(helper_geometry, false_in)
    links.new(set_position.outputs["Geometry"], true_in)
    links.new(next(socket for socket in switch.outputs if socket.enabled), remove.inputs["Geometry"])
    return _geometry_output(remove)


def _build_display_node_tree(node_group, subdiv_group):
    """表示用ノードグループの中身を組み直す。

    オブジェクトモード: Object Info(ヘルパー) -> 変形への追従 -> 出力
    編集モード: 入力ジオメトリ(ケージ) -> 細分化ノードグループ -> 出力
    """
    node_group.nodes.clear()
    node_group.interface.clear()

    node_group.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    node_group.interface.new_socket(_OBJECT_SOCKET_NAME, in_out='INPUT', socket_type='NodeSocketObject')
    node_group.interface.new_socket(_EDIT_PREVIEW_SOCKET_NAME, in_out='INPUT', socket_type='NodeSocketBool')
    level_socket = node_group.interface.new_socket(
        _PREVIEW_LEVEL_SOCKET_NAME, in_out='INPUT', socket_type='NodeSocketInt'
    )
    level_socket.default_value = 1
    level_socket.min_value = 0
    level_socket.max_value = 6
    node_group.interface.new_socket(_FOLLOW_SOCKET_NAME, in_out='INPUT', socket_type='NodeSocketBool')
    deform_level = node_group.interface.new_socket(
        _DEFORM_LEVEL_SOCKET_NAME, in_out='INPUT', socket_type='NodeSocketInt'
    )
    deform_level.default_value = 2
    deform_level.min_value = 0
    deform_level.max_value = 4
    node_group.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')

    nodes = node_group.nodes
    links = node_group.links

    group_input = nodes.new("NodeGroupInput")
    group_input.location = (-540, 0)
    object_info = nodes.new("GeometryNodeObjectInfo")
    object_info.location = (-300, -140)
    object_info.transform_space = 'ORIGINAL'
    switch = nodes.new("GeometryNodeSwitch")
    switch.input_type = 'GEOMETRY'
    switch.location = (60, 0)
    group_output = nodes.new("NodeGroupOutput")
    group_output.location = (260, 0)

    switch_in, false_in, true_in = _switch_sockets(switch)

    links.new(group_input.outputs[_OBJECT_SOCKET_NAME], object_info.inputs["Object"])
    links.new(group_input.outputs[_EDIT_PREVIEW_SOCKET_NAME], switch_in)

    # 変形のプロキシは、生成に使うのと同じ細分化グループで作る(RM の縮み補正のような
    # 形に対して非線形な処理も、プロキシが拾ってくれる)
    proxy = _add_preview_subdiv_node(
        node_group, subdiv_group, group_input.outputs[_DEFORM_LEVEL_SOCKET_NAME]
    )
    if proxy is not None:
        proxy.label = "Deform Proxy"
        proxy.location = (-300, -600)
        links.new(group_input.outputs["Geometry"], _geometry_input(proxy))
    links.new(
        _add_deform_follow(node_group, group_input, _geometry_output(object_info), proxy),
        false_in,
    )

    subdiv_node = _add_preview_subdiv_node(
        node_group, subdiv_group, group_input.outputs[_PREVIEW_LEVEL_SOCKET_NAME]
    )
    if subdiv_node is None:
        links.new(group_input.outputs["Geometry"], true_in)
    else:
        links.new(group_input.outputs["Geometry"], _geometry_input(subdiv_node))
        links.new(_geometry_output(subdiv_node), true_in)
    _expose_node_inputs(node_group, group_input, [subdiv_node, proxy])

    switch_out = next(socket for socket in switch.outputs if socket.enabled)
    links.new(switch_out, group_output.inputs["Geometry"])

    _hide_inputs_in_modifier(node_group)


def _hide_inputs_in_modifier(node_group):
    """表示用グループの入力をモディファイアUIから隠す。

    値はすべてアドオン側(パネルとPython)が制御するので、モディファイアの画面には
    出さない。設定は同じタブに出す専用パネルからいじる。
    """
    for item in node_group.interface.items_tree:
        if item.item_type != 'SOCKET' or item.in_out != 'INPUT':
            continue
        try:
            item.hide_in_modifier = True
        except AttributeError:
            pass


def _needs_rebuild(node_group, subdiv_group):
    """既存の表示用グループが今の構成と食い違っていないか調べる。

    旧バージョン(Object Info だけの構成)で作られたグループや、埋め込んだ細分化
    グループが変わっている場合に作り直す。
    """
    input_names = set(_input_identifiers(node_group).keys())
    if not set(_REQUIRED_INPUT_NAMES).issubset(input_names):
        return True

    if subdiv_group is None:
        return False

    embedded = None
    for node in node_group.nodes:
        if node.bl_idname == 'GeometryNodeGroup' and node.node_tree == subdiv_group:
            embedded = node
            break
    if embedded is None:
        return True

    # ノード設定を外へ出す入力が揃っているか(細分化グループの入力が増えた場合や、
    # この仕組みを入れる前に作られた表示用グループをここで検出して組み直す)
    for _panel, source in node_input_sockets(subdiv_group):
        if is_editable_socket(source) and source.name not in input_names:
            return True

    # 入力がモディファイアUIに出たままの古い構成なら組み直す
    for item in node_group.interface.items_tree:
        if item.item_type != 'SOCKET' or item.in_out != 'INPUT':
            continue
        if not getattr(item, "hide_in_modifier", True):
            return True
    return False


def _set_result_object(modifier, helper_obj):
    identifiers = _input_identifiers(modifier.node_group)
    object_id = identifiers.get(_OBJECT_SOCKET_NAME)
    if object_id is None:
        raise RuntimeError(
            rpt_(
                "The display node group '{name}' has no input socket '{socket}'"
            ).format(name=modifier.node_group.name, socket=_OBJECT_SOCKET_NAME)
        )
    getattr(modifier.properties.inputs, object_id).value = helper_obj


def _restore_users(node_group):
    """組み直した表示用グループを使っている全モディファイアの入力を設定し直す。

    インターフェースを作り直すとモディファイア側の入力値はすべて外れるため、同じグループを
    共有している他のオブジェクトまで結果が表示されなくなる(実測で確認済み)。
    """
    for obj in bpy.data.objects:
        if obj.type != 'MESH' or obj.library is not None:
            continue
        modifier = obj.modifiers.get(DISPLAY_MODIFIER_NAME)
        if modifier is None or modifier.type != 'NODES' or modifier.node_group != node_group:
            continue
        helper = obj.xxxl0c_multi_level_subdiv.output_object
        if helper is not None and not helper_is_foreign(obj, helper):
            _set_result_object(modifier, helper)
        obj.update_tag()
        sync_edit_preview(obj, force=True)


def ensure_display_node_group(subdiv_group=None):
    """結果表示用のノードグループを取得する(無ければ作る / 構成が古ければ組み直す)。"""
    name = _display_group_name(subdiv_group)
    node_group = bpy.data.node_groups.get(name)
    if node_group is None:
        node_group = bpy.data.node_groups.new(name, 'GeometryNodeTree')
        _build_display_node_tree(node_group, subdiv_group)
    elif _needs_rebuild(node_group, subdiv_group):
        _build_display_node_tree(node_group, subdiv_group)
        _restore_users(node_group)
    return node_group


def _remove_stale_display_modifiers(src_obj, keep):
    """旧バージョンや重複した表示用モディファイアを取り除く。"""
    for modifier in list(src_obj.modifiers):
        if modifier == keep or modifier.type != 'NODES':
            continue
        node_group = modifier.node_group
        if modifier.name in _LEGACY_MODIFIER_NAMES or (
            node_group is not None and node_group.name.startswith(DISPLAY_NODE_GROUP_NAME)
        ):
            src_obj.modifiers.remove(modifier)


def ensure_display_modifier(src_obj, helper_obj, subdiv_group=None):
    """元オブジェクトに結果表示用モディファイアを設定する(無ければ追加)。"""
    node_group = ensure_display_node_group(subdiv_group)

    modifier = src_obj.modifiers.get(DISPLAY_MODIFIER_NAME)
    if modifier is None or modifier.type != 'NODES':
        if modifier is not None:
            src_obj.modifiers.remove(modifier)
        modifier = src_obj.modifiers.new(name=DISPLAY_MODIFIER_NAME, type='NODES')

    _remove_stale_display_modifiers(src_obj, modifier)

    modifier.node_group = node_group
    _set_result_object(modifier, helper_obj)
    # 入力ソケットへの書き込みは自動では再評価タグが立たない(sync_edit_preview 参照)
    src_obj.update_tag()

    # グループを組み直した場合は入力値がリセットされるため、レベルも計算し直す
    sync_edit_preview(src_obj, force=True)
    return modifier


def remove_display_modifier(src_obj):
    """結果表示用モディファイアを取り除く(旧バージョンのものも含む)。"""
    modifier = src_obj.modifiers.get(DISPLAY_MODIFIER_NAME)
    if modifier is not None:
        src_obj.modifiers.remove(modifier)
    _remove_stale_display_modifiers(src_obj, None)
    _preview_synced_names.discard(src_obj.name)


def mark_helper_owner(helper, src_obj):
    """ヘルパーに持ち主を記録する。

    ID ポインタで持つとヘルパー側からの参照になり、持ち主を削除しても
    「ヘルパーが持ち主を参照し、持ち主がヘルパーを参照する」相互参照で
    どちらも消えなくなる(実測で確認済み)。名前を文字列で持てば参照は作らない。
    """
    if helper is not None:
        helper[_HELPER_OWNER_KEY] = src_obj.name


def helper_is_foreign(src_obj, helper):
    """ヘルパーが別のオブジェクトのものか(=このオブジェクトが複製された側か)を返す。

    オブジェクトを複製すると設定もモディファイアの参照もそのままコピーされるため、
    複製元と複製先が同じヘルパーを指す。そのまま生成すると、後から生成した方の形が
    両方の表示に出てしまう(実測で確認済み)。持ち主の記録と食い違っていれば
    複製された側だと判断して切り離す。

    記録された名前のオブジェクトが居なければ、複製ではなく持ち主のリネーム
    (次の生成で記録が更新される)。記録が無い / 文字列でない(この仕組みより前の
    形式)場合も自分のものとして扱う。
    """
    if helper is None:
        return False
    recorded = helper.get(_HELPER_OWNER_KEY)
    if not isinstance(recorded, str) or not recorded:
        return False
    if recorded == src_obj.name:
        return False
    return recorded in bpy.data.objects


def unlink_from_all_collections(obj):
    """オブジェクトを全コレクションから外し、アウトライナーに出ないようにする。

    旧バージョン(結果を可視オブジェクトとして別途置く方式)で作られた出力
    オブジェクトを、新方式のヘルパーへ移行するのにも使う。
    """
    for collection in list(obj.users_collection):
        collection.objects.unlink(obj)


def compute_preview_level(obj):
    """編集モードのプレビューに使うレベルを返す。

    メッシュ内の最大レベルに合わせていた時期もあったが、1面だけ高いレベルを
    指定しただけで全体がそのレベルで細分化されて重くなるため、基準レベルを
    そのまま使う。
    """
    return max(0, obj.xxxl0c_multi_level_subdiv.base_level)


def current_preview_level(obj):
    """UI表示用のプレビューレベル。"""
    return compute_preview_level(obj)


def sync_edit_preview(obj, force=False):
    """編集モードのプレビュー状態を、そのオブジェクトのモディファイアへ反映する。

    Geometry Nodes 側には編集モードかどうかを判定する手段が無いため、Python から
    Switch の Bool 入力とプレビューレベルを書き込む。書き込むのは **編集モードを
    出入りした瞬間だけ** で、編集モード中にレベル属性を書き換えても表示は動かさない
    (設定するたびにプレビュー全体が一律の最大レベルへ切り替わり、表示がガラッと
    変わってしまうため)。

    force=True のときは編集モード継続中でもレベルを計算し直す
    (edit_preview の切り替えや基準レベルの変更など、明示的な操作からの呼び出し用)。

    戻り値は 'entered' / 'exited' / None(遷移なし)。
    """
    if obj is None or obj.type != 'MESH':
        return None

    modifier = obj.modifiers.get(DISPLAY_MODIFIER_NAME)
    if modifier is None or modifier.type != 'NODES' or modifier.node_group is None:
        _preview_synced_names.discard(obj.name)
        return None

    identifiers = _input_identifiers(modifier.node_group)
    preview_id = identifiers.get(_EDIT_PREVIEW_SOCKET_NAME)
    level_id = identifiers.get(_PREVIEW_LEVEL_SOCKET_NAME)
    if preview_id is None or level_id is None:
        # 旧構成の表示用グループ。次回の生成で組み直される
        return None

    settings = obj.xxxl0c_multi_level_subdiv
    use_preview = bool(settings.edit_preview)
    want_preview = use_preview and obj.mode == 'EDIT'
    was_preview = obj.name in _preview_synced_names

    transition = None
    if want_preview and not was_preview:
        transition = 'entered'
    elif not want_preview and was_preview:
        transition = 'exited'

    changed = False
    inputs = modifier.properties.inputs

    if getattr(inputs, preview_id).value != want_preview:
        getattr(inputs, preview_id).value = want_preview
        changed = True

    # プレビューのレベルを決めるのは編集モードに入った瞬間だけ。編集中は固定する
    # (force はパネルからの明示操作。オブジェクトモードでも UI 表示と値を揃えておく)
    if transition == 'entered' or force:
        level = compute_preview_level(obj)
        if getattr(inputs, level_id).value != level:
            getattr(inputs, level_id).value = level
            changed = True

    if want_preview:
        _preview_synced_names.add(obj.name)
    else:
        _preview_synced_names.discard(obj.name)

    # 変形への追従はバインド済みの結果があるときだけ有効にする(無ければプロキシも作らない)
    helper = settings.output_object
    follow = bool(
        settings.follow_deformation and helper is not None and has_binding(helper.data)
    )
    for socket_name, value in (
        (_FOLLOW_SOCKET_NAME, follow),
        (_DEFORM_LEVEL_SOCKET_NAME, settings.deform_level),
    ):
        socket_id = identifiers.get(socket_name)
        if socket_id is not None and getattr(inputs, socket_id).value != value:
            getattr(inputs, socket_id).value = value
            changed = True

    # ノード設定は編集モードの出入りで切り替える類の値ではないので常に同期する
    for socket_name, value in node_input_overrides(settings).items():
        socket_id = identifiers.get(socket_name)
        if socket_id is None:
            continue
        try:
            if getattr(inputs, socket_id).value != value:
                getattr(inputs, socket_id).value = value
                changed = True
        except TypeError as exc:
            print(
                rpt_(
                    "[xxxL0C: Multi-level Subdiv] Could not set '{socket}' to '{value}' in the edit "
                    "preview: {error}"
                ).format(socket=socket_name, value=value, error=exc)
            )

    # プレビューしないときは編集モードで結果を出さない(ケージだけが見える従来の挙動)
    if modifier.show_in_editmode != use_preview:
        modifier.show_in_editmode = use_preview
        changed = True

    # modifier.properties.inputs への書き込みは depsgraph の再評価タグを立てないため、
    # 明示的に更新を要求しないと古い評価結果が出たままになる(実測で確認済み)。
    # 値が変わったときだけ呼ぶので、これ自体が更新ループにはならない
    if changed:
        obj.update_tag()

    return transition


def reset_preview_state():
    """追跡している編集プレビューの状態を捨てる(ファイル読み込み時など)。

    覚えているのは前のファイルのオブジェクト名なので、残すと別ファイルの同名
    オブジェクトを「既にプレビュー中」と誤認する。
    """
    _preview_synced_names.clear()


def sync_edit_previews():
    """編集モード中のオブジェクトと、前回プレビューを有効にしたオブジェクトを同期する。

    3Dビューのコンテキストに依存しないよう、編集モードかどうかは Object.mode を
    直接見ている(ハンドラやタイマーから呼ばれても正しく判定できる)。実際に
    処理が走るのは表示用モディファイアを持つオブジェクトだけ。

    戻り値は、この呼び出しで編集モードを抜けたと判定したオブジェクト名の集合
    (ライブ更新側が「抜けた時点での再生成」を確実に行うために使う)。
    """
    names = set(_preview_synced_names)
    for obj in bpy.data.objects:
        if obj.type == 'MESH' and obj.mode == 'EDIT':
            names.add(obj.name)

    exited = set()
    for name in sorted(names):
        obj = bpy.data.objects.get(name)
        if obj is None:
            _preview_synced_names.discard(name)
            continue
        if sync_edit_preview(obj) == 'exited':
            exited.add(name)
    return exited
