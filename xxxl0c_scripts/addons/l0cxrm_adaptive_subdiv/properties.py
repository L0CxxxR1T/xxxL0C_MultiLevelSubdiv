"""RM Adaptive Subdivision の設定を保持する PropertyGroup。"""

import bpy

# 面属性による可変レベル分割で使う属性名（仕様上ハードコード、ソケット化しない）
LEVEL_ATTR_NAME = "subdivision_level"

# 辺ごとの細分化レベルの上書き（Edge / Int）。その辺に沿った分割数を 2^値 までに抑える。
# 0 は「この辺は分割しない」。負の値は上書きなし
EDGE_LEVEL_ATTR_NAME = "subdivision_level_edge"
EDGE_LEVEL_NONE = -1

# 既存の RM_SubdivisionSurface ノードグループのデフォルト名
DEFAULT_NODE_GROUP_NAME = "RM_SubdivisionSurface"

# スムーズモードの選択で「ノードグループ側の既定値をそのまま使う」ことを表す値
DEFAULT_MENU_VALUE = 'DEFAULT'

# 細分化ノードグループ側の Menu ソケット名
UV_SMOOTH_SOCKET_NAME = "UV"
BOUNDARY_SMOOTH_SOCKET_NAME = "Boundary"

# レベルを決める入力。値はアドオンが面ごとのレベルから書き込むので、パネルには出さない
LEVEL_SOCKET_NAMES = ("Viewport", "Render", "Override Simplify Subdivision Limit", "Level")

# パネルから編集できる入力の型(interface の socket_type -> 値を持つフィールド)
_NODE_INPUT_FIELDS = {
    'NodeSocketFloat': "float_value",
    'NodeSocketInt': "int_value",
    'NodeSocketBool': "bool_value",
    'NodeSocketMenu': "menu_name",
}

# 細分化ノードグループ側のクリース強度ソケット名。メッシュの crease_edge /
# crease_vert 属性に掛かる乗数で、ノードグループ側の既定値は0.0（クリース無効）
EDGE_CREASE_SOCKET_NAME = "Edge Crease"
VERTEX_CREASE_SOCKET_NAME = "Vertex Crease"

# 動的 items の EnumProperty は、返したタプルの文字列を Python 側で保持し続けないと
# Blender がダングリング参照を持つ(bpy の既知の注意点)。ここで掴んでおく
_menu_items_cache = {}


def get_menu_socket_items(node_group, socket_name):
    """細分化ノードグループの Menu ソケットが取りうる項目名を返す。

    Menu ソケット自体は選択肢の定義を持たないため(interface 側に enum_items が無い)、
    Group Input の該当出力から繋がっている Menu Switch ノードの定義を辿る。
    """
    if node_group is None:
        return []
    for node in node_group.nodes:
        if node.bl_idname != 'NodeGroupInput':
            continue
        socket = node.outputs.get(socket_name)
        if socket is None or socket.type != 'MENU':
            continue
        for link in socket.links:
            enum_definition = getattr(link.to_node, "enum_definition", None)
            if enum_definition is not None:
                return [item.name for item in enum_definition.enum_items]
    return []


def get_menu_socket_default(node_group, socket_name):
    """細分化ノードグループの Menu ソケットの既定値(項目名)を返す。見つからなければ None。

    ノードを新規作成したときの Menu 入力は先頭の項目になるため、ノードグループ本来の
    既定値を使いたい場面ではこちらを引く。
    """
    if node_group is None:
        return None
    for item in node_group.interface.items_tree:
        if (
            item.item_type == 'SOCKET'
            and item.in_out == 'INPUT'
            and item.name == socket_name
            and item.socket_type == 'NodeSocketMenu'
        ):
            return item.default_value
    return None


def node_input_sockets(node_group):
    """パネルから編集する細分化グループの入力を、(パネル名 or None, interface ソケット) で返す。

    ジオメトリとレベルの入力は除く。値を持てない型(ベクトルなど)も含めて返すので、
    呼び出し側は socket_type で扱えるか判断する。
    """
    if node_group is None:
        return []
    result = []
    for item in node_group.interface.items_tree:
        if item.item_type != 'SOCKET' or item.in_out != 'INPUT':
            continue
        if item.socket_type == 'NodeSocketGeometry' or item.name in LEVEL_SOCKET_NAMES:
            continue
        parent = item.parent.name if item.parent is not None and item.parent.name else None
        result.append((parent, item))
    return result


def _socket_type_base(socket_type):
    """NodeSocketFloatFactor などのサブタイプ付きの名前を基本型へ寄せる。"""
    for base in _NODE_INPUT_FIELDS:
        if socket_type.startswith(base):
            return base
    return socket_type


def is_editable_socket(socket):
    return _socket_type_base(socket.socket_type) in _NODE_INPUT_FIELDS


def _fallback_value(settings, socket):
    """まだ値を持っていない入力の初期値。

    ノード設定をパネルで持つ前の設定(スムーズモード・クリース強度)があればそれを引き継ぎ、
    無ければノードグループ側の既定値を使う。クリース強度はノードグループ側の既定が0.0
    (無効)なので、旧設定の既定1.0を引き継がないとクリースが効かなくなる。
    """
    base = _socket_type_base(socket.socket_type)
    # 旧設定は登録を外したので、ファイルに残っている IDProperty を直接読む(既定は1.0だった)
    legacy = {
        EDGE_CREASE_SOCKET_NAME: settings.get("edge_crease", 1.0),
        VERTEX_CREASE_SOCKET_NAME: settings.get("vertex_crease", 1.0),
    }
    if base == 'NodeSocketFloat' and socket.name in legacy:
        return legacy[socket.name]
    if base == 'NodeSocketMenu':
        legacy_menu = {
            UV_SMOOTH_SOCKET_NAME: settings.get("uv_smooth"),
            BOUNDARY_SMOOTH_SOCKET_NAME: settings.get("boundary_smooth"),
        }.get(socket.name)
        items = get_menu_socket_items(settings.node_group, socket.name)
        # 旧設定の EnumProperty は index で保存されている(0は「ノードグループの既定」)
        if isinstance(legacy_menu, int) and 0 < legacy_menu <= len(items):
            return items[legacy_menu - 1]
        return getattr(socket, "default_value", "") or ""
    return getattr(socket, "default_value", None)


def _clamp(socket, value):
    low = getattr(socket, "min_value", None)
    high = getattr(socket, "max_value", None)
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def find_node_input(settings, name):
    for item in settings.node_inputs:
        if item.name == name:
            return item
    return None


def node_inputs_out_of_sync(settings):
    """パネルに出すべき入力のうち、まだ値の置き場や範囲付きの表示用プロパティが無いものがあるか。"""
    for _panel, socket in node_input_sockets(settings.node_group):
        if not is_editable_socket(socket):
            continue
        item = find_node_input(settings, socket.name)
        if item is None or item.socket_type != _socket_type_base(socket.socket_type):
            return True
        if _range_key(socket) is not None and range_property_name(socket) is None:
            return True
    return False


# 範囲付きの表示用プロパティ。(型, 最小, 最大, サブタイプ) -> L0CxRMNodeInputValue 上のプロパティ名
_range_properties = {}


def _range_key(socket):
    base = _socket_type_base(socket.socket_type)
    if base not in ('NodeSocketFloat', 'NodeSocketInt'):
        return None
    return (
        base,
        getattr(socket, "min_value", None),
        getattr(socket, "max_value", None),
        getattr(socket, "subtype", 'NONE') or 'NONE',
    )


def ensure_range_property(socket):
    """ソケットと同じ範囲・サブタイプを持つ表示用プロパティを用意し、その名前を返す。

    範囲は RNA プロパティの定義に固定されるため、値の置き場(float_value / int_value)の
    範囲をソケットごとに変えられない。範囲の組み合わせごとに、置き場を読み書きするだけの
    プロパティをクラスへ後から足して、パネルではそちらを出す。RNA の登録なので
    ID の書き込み制限は受けないが、念のため描画中ではなく同期時に呼ぶ。
    """
    key = _range_key(socket)
    if key is None:
        return None
    name = _range_properties.get(key)
    if name is not None:
        return name

    base, low, high, subtype = key
    name = f"range_value_{len(_range_properties)}"
    field = _NODE_INPUT_FIELDS[base]

    def get(self):
        return getattr(self, field)

    def set(self, value):
        if low is not None:
            value = max(low, value)
        if high is not None:
            value = min(high, value)
        # 置き場側の update で再生成待ち・プレビュー同期が走る
        setattr(self, field, value)

    options = {"get": get, "set": set}
    if low is not None:
        options["min"] = low
    if high is not None:
        options["max"] = high
    if base == 'NodeSocketFloat':
        if subtype in {item.identifier for item in bpy.types.FloatProperty.bl_rna.properties["subtype"].enum_items}:
            options["subtype"] = subtype
        prop = bpy.props.FloatProperty(**options)
    else:
        prop = bpy.props.IntProperty(**options)
    setattr(L0CxRMNodeInputValue, name, prop)
    _range_properties[key] = name
    return name


def range_property_name(socket):
    """用意済みの表示用プロパティ名を返す(描画用。無ければ None)。"""
    key = _range_key(socket)
    return _range_properties.get(key) if key is not None else None


def _remove_range_properties():
    for name in _range_properties.values():
        if hasattr(L0CxRMNodeInputValue, name):
            delattr(L0CxRMNodeInputValue, name)
    _range_properties.clear()


def sync_node_inputs(settings):
    """細分化グループの入力に対応する値の置き場を用意する(既にあるものはそのまま)。

    値はソケット名で持つので、ノードグループを差し替えても同じ名前の入力は値を引き継ぐ。
    型が変わっていた入力だけ初期値で作り直す。描画中は ID を書き換えられないため、
    ノードグループの変更時・生成時・パネルのボタンから呼ぶ。
    """
    changed = False
    for _panel, socket in node_input_sockets(settings.node_group):
        if not is_editable_socket(socket):
            continue
        base = _socket_type_base(socket.socket_type)
        ensure_range_property(socket)
        item = find_node_input(settings, socket.name)
        if item is not None and item.socket_type == base:
            continue
        if item is None:
            item = settings.node_inputs.add()
            item.name = socket.name
        item.socket_type = base
        value = _fallback_value(settings, socket)
        if value is not None:
            item.set_raw_value(value)
        changed = True
    return changed


def node_input_overrides(settings):
    """細分化グループへ書き込む入力値({ソケット名: 値})を返す。

    細分化本体の評価(gn_eval)と編集プレビュー(display)の両方で同じ値を使う。
    値の置き場がまだ無い入力は、sync_node_inputs で作られるのと同じ初期値を使う。
    """
    overrides = {}
    for _panel, socket in node_input_sockets(settings.node_group):
        if not is_editable_socket(socket):
            continue
        base = _socket_type_base(socket.socket_type)
        item = find_node_input(settings, socket.name)
        if item is not None and item.socket_type == base:
            value = item.raw_value()
        else:
            value = _fallback_value(settings, socket)
        if value is None:
            continue
        if base == 'NodeSocketMenu':
            if value not in get_menu_socket_items(settings.node_group, socket.name):
                continue
        elif base in ('NodeSocketFloat', 'NodeSocketInt'):
            value = _clamp(socket, value)
        overrides[socket.name] = value
    return overrides


def _default_node_group_poll(self, node_group):
    return node_group.type == 'GEOMETRY'


def _node_input_update(self, context):
    _mark_dirty_update(self, context)


def _menu_value_items(self, context):
    obj = self.id_data
    node_group = obj.rm_adaptive_subdiv.node_group if obj is not None else None
    names = get_menu_socket_items(node_group, self.name)
    items = [(name, name, "") for name in names] or [("", "（選択肢がありません）", "")]
    _menu_items_cache[(node_group.name if node_group else "", self.name)] = items
    return items


def _menu_value_get(self):
    obj = self.id_data
    names = get_menu_socket_items(obj.rm_adaptive_subdiv.node_group, self.name)
    return names.index(self.menu_name) if self.menu_name in names else 0


def _menu_value_set(self, value):
    obj = self.id_data
    names = get_menu_socket_items(obj.rm_adaptive_subdiv.node_group, self.name)
    if 0 <= value < len(names):
        self.menu_name = names[value]


class L0CxRMNodeInputValue(bpy.types.PropertyGroup):
    """細分化グループの入力1つぶんの値。name がソケット名。

    型ごとに別のフィールドを持ち、socket_type で今どれを使っているかを示す。
    Menu は選択肢がノードグループごとに変わるため、index ではなく項目名(menu_name)で持つ。
    """

    socket_type: bpy.props.StringProperty()
    float_value: bpy.props.FloatProperty(update=_node_input_update)
    int_value: bpy.props.IntProperty(update=_node_input_update)
    bool_value: bpy.props.BoolProperty(update=_node_input_update)
    menu_name: bpy.props.StringProperty()
    menu_value: bpy.props.EnumProperty(
        items=_menu_value_items,
        get=_menu_value_get,
        set=_menu_value_set,
        update=_node_input_update,
    )

    def raw_value(self):
        field = _NODE_INPUT_FIELDS.get(self.socket_type)
        return getattr(self, field) if field else None

    def set_raw_value(self, value):
        field = _NODE_INPUT_FIELDS.get(self.socket_type)
        if field is None:
            return
        # 初期化で update を走らせない(まとめて1回だけ再生成させる)ため IDProperty に直接書く
        self[field] = type(getattr(self, field))(value)


def _mark_dirty_update(self, context):
    # ライブ更新が有効なオブジェクトの設定が変わったら再生成待ちにする。
    # モジュール読み込み順の都合上(properties.pyはlive_update.pyより先に
    # 読み込まれる)、循環importを避けるため関数内で遅延importする
    from . import display
    from . import live_update
    live_update.mark_dirty(self.id_data)
    # 基準レベルの変更などは編集プレビューのレベルにも影響するので、明示操作として
    # force=True で反映する(通常は編集モードを出入りしたときしかレベルを更新しない)
    display.sync_edit_preview(self.id_data, force=True)


def _sync_edit_preview_update(self, context):
    # 編集プレビューの切り替えは再生成を伴わないので、表示側の同期だけ行う。
    # display.py は properties.py を import しているため、循環importを避けて遅延importする
    from . import display
    display.sync_edit_preview(self.id_data, force=True)


def _overlay_redraw_update(self, context):
    from . import level_overlay
    level_overlay.tag_redraw(context)


def _on_enabled_update(self, context):
    # 有効化した時点でノードグループが未設定なら、既定のRM_SubdivisionSurfaceを自動設定する
    if self.enabled and self.node_group is None:
        default_group = get_default_node_group()
        if default_group is not None:
            self.node_group = default_group
    sync_node_inputs(self)
    _mark_dirty_update(self, context)


def _on_node_group_update(self, context):
    sync_node_inputs(self)
    _mark_dirty_update(self, context)


def _engine_get(self):
    from .standard_group import is_standard_node_group
    return 1 if is_standard_node_group(self.node_group) else 0


def _engine_set(self, value):
    from .standard_group import ensure_standard_node_group, is_standard_node_group
    if value == 1:
        self.node_group = ensure_standard_node_group()
    elif is_standard_node_group(self.node_group):
        self.node_group = get_default_node_group()


class L0CxRMAdaptiveSubdivSettings(bpy.types.PropertyGroup):
    enabled: bpy.props.BoolProperty(
        name="有効",
        description="このオブジェクトで可変細分化レベル機能を使用します",
        default=False,
        update=_on_enabled_update,
    )

    node_group: bpy.props.PointerProperty(
        name="ノードグループ",
        description="各領域の細分化本体として使用する Geometry Nodes グループ",
        type=bpy.types.NodeTree,
        poll=_default_node_group_poll,
        update=_on_node_group_update,
    )

    engine: bpy.props.EnumProperty(
        name="細分化エンジン",
        description="各領域の細分化に使うノードを選びます",
        items=[
            ('NODE_GROUP', "ノードグループ", "指定した Geometry Nodes グループで細分化します"),
            (
                'STANDARD', "標準ノード",
                "Blender 標準の Subdivision Surface ノードで細分化します"
                "（ラッパーのノードグループを自動で作成して使います）",
            ),
        ],
        get=_engine_get,
        set=_engine_set,
    )

    node_inputs: bpy.props.CollectionProperty(type=L0CxRMNodeInputValue)

    base_level: bpy.props.IntProperty(
        name="基準レベル",
        description=(
            "subdivision_level 属性が無い面、または値が負の面に適用するフォールバック"
            "レベルです。属性値0は「細分化しない（元メッシュのまま）」という指定"
            "として扱われ、この基準レベルにはフォールバックしません"
        ),
        default=1,
        min=0,
        max=6,
        update=_mark_dirty_update,
    )

    output_object: bpy.props.PointerProperty(
        name="結果ヘルパー",
        description=(
            "生成された細分化結果を保持する内部用オブジェクト。どのコレクションにも"
            "リンクされないためアウトライナーや3Dビューには現れず、元オブジェクトに"
            "追加されるモディファイア経由で表示されます。手動で変更する必要はありません"
        ),
        type=bpy.types.Object,
    )

    stitch_boundary: bpy.props.BoolProperty(
        name="境界を縫合する",
        description="レベル差のある領域の境界をスナップして縫合します。オフの場合は分離結果をそのまま結合するだけになります（デバッグ用）",
        default=True,
        update=_mark_dirty_update,
    )

    boundary_method: bpy.props.EnumProperty(
        name="境界の割り方",
        description="レベル差のある境界で、どちら側のトポロジーを変えて繋ぐかを選びます",
        items=[
            (
                'DISSOLVE_HIGH',
                "高レベル側を間引く",
                "高レベル側の境界にできる中間点を溶解し、低レベル側の面は四角のまま"
                "残します。境界に沿って三角形が均等に並ぶため、細長い三角形が"
                "出にくくなります",
            ),
            (
                'SUBDIVIDE_LOW',
                "低レベル側を分割する",
                "低レベル側の境界エッジを分割して高レベル側の点に合わせます（従来方式）。"
                "低レベル側の面がN-gonになり、三角面化で細長い三角形や一点集中の扇が"
                "できることがあります",
            ),
        ],
        default='DISSOLVE_HIGH',
        update=_mark_dirty_update,
    )

    triangulate_boundary: bpy.props.BoolProperty(
        name="境界を三角面化する",
        description="縫合でN-gon化した境界面を三角面化します",
        default=True,
        update=_mark_dirty_update,
    )

    weld_boundary_uv: bpy.props.BoolProperty(
        name="境界のUVを結合する",
        description=(
            "レベル境界で重なる頂点のUVを揃えます。細分化レベルが違うと同じ頂点でも"
            "UVの補間量が変わって値がわずかにずれ、頂点が溶接されてもUVだけ割れたまま"
            "残ります(テクスチャに継ぎ目が出ます)。低レベル側の値を基準に揃えます。"
            "元からUVシームが通っている頂点はそのまま残します"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    merge_distance: bpy.props.FloatProperty(
        name="溶接距離",
        description="境界頂点を溶接する際の許容距離",
        default=1e-5,
        min=0.0,
        max=0.1,
        precision=6,
        update=_mark_dirty_update,
    )

    context_skirt_rings: bpy.props.IntProperty(
        name="文脈スカートの幅（リング数）",
        description=(
            "領域を切り出して単独評価すると、その切り口がGeometry Nodesの"
            "Subdivision Surfaceにとって本物の開いた境界になり、切り口付近の"
            "形状が閉じた全体形状での本来の見え方から目に見えてズレる/"
            "折れ曲がることがあります(実測で確認済み)。この設定を有効にすると、"
            "評価時にだけ隣接レベルの面を指定リング分だけ一時的に巻き込み"
            "(スカート)、評価後にそのスカート部分を切り捨てます。本物の境界が"
            "コア領域から離れた場所に来るぶん、コア領域の形状が本来の見え方に"
            "近づきます(検証: スカートを使った場合、閉じた全体形状で評価した"
            "場合との位置の誤差が0になることを確認済み)。0でこの処理を無効化します"
        ),
        default=2,
        min=0,
        max=5,
        update=_mark_dirty_update,
    )

    transition_buffer_rings: bpy.props.IntProperty(
        name="遷移帯の幅（リング数）",
        description=(
            "レベル境界の低レベル側を、境界から指定リング分だけ一時的に"
            "高レベルへ格上げして評価し、その位置を元のレベルへ向けて"
            "徐々にブレンドします。急激な解像度差を遷移帯全体になだらかに"
            "分散させることで、境界の縫合三角形が極端に細長くなる"
            "（スリバー三角形）のを緩和する狙いですが、境界に極(pole)が"
            "近いと頂点数の対応がズレて逆に非多様体や退化三角形を生む"
            "ことが確認されています。実験的機能のため既定では0（無効）"
        ),
        default=0,
        min=0,
        max=5,
        update=_mark_dirty_update,
    )





    smooth_seam: bpy.props.BoolProperty(
        name="境界のズレを内側へ馴染ませる",
        description=(
            "境界は位置を合わせて溶接しているだけで、面の向き(曲率)は"
            "レベルごとに独立しているため段差が目立つことがあります。"
            "境界で生じた位置補正量を、内側へ数リング分だけ減衰させながら"
            "伝播させることで段差を馴染ませます(反復平均ではない一方向の"
            "拡散なので、三角面化した部分でも波打ちません)"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    smooth_seam_rings: bpy.props.IntProperty(
        name="伝播させるリング数",
        description="境界の位置補正量を、低レベル側の内側へ何リング分まで伝播させるか",
        default=3,
        min=1,
        max=10,
        update=_mark_dirty_update,
    )

    smooth_seam_factor: bpy.props.FloatProperty(
        name="減衰率",
        description="1リング進むごとに補正量へ掛ける係数。小さいほど早く減衰し、影響範囲が狭くなります",
        default=0.6,
        min=0.0,
        max=1.0,
        update=_mark_dirty_update,
    )

    edit_preview: bpy.props.BoolProperty(
        name="編集モードでプレビュー",
        description=(
            "編集モード中は、生成済みの可変レベル結果の代わりに、ケージ全体を"
            "基準レベルで細分化したプレビューを表示します。編集中は可変レベルの"
            "再生成を行わない（抜けてからまとめて行う）ため、古い結果が残るのを"
            "避ける目的です。表示は Geometry Nodes が直接行うので、編集操作への"
            "追従は自動更新より軽快です。オフにすると編集モードではケージだけが"
            "見えます"
        ),
        default=True,
        update=_sync_edit_preview_update,
    )

    level_overlay: bpy.props.BoolProperty(
        name="レベルを色分け表示",
        description=(
            "編集モード中、面を細分化レベルごとの色で塗り、辺の上書きを太線で表示します。"
            "属性で指定していない面(基準レベルになる面)は薄く表示されます。"
            "3Dビューのオーバーレイを切ると一緒に消えます"
        ),
        default=True,
        update=_overlay_redraw_update,
    )

    level_overlay_opacity: bpy.props.FloatProperty(
        name="不透明度",
        description="レベルの色分け表示の不透明度",
        default=0.35,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
        update=_overlay_redraw_update,
    )

    follow_deformation: bpy.props.BoolProperty(
        name="変形に追従",
        description=(
            "シェイプキーや前段のモディファイア(アーマチュアなど)による変形に、生成結果を"
            "毎フレーム追従させます。ケージを「変形の精度」のレベルで一律に細分化した"
            "プロキシを毎フレーム作るぶん、再生が少し重くなります。シェイプキーも前段の"
            "モディファイアも無いオブジェクトでは何もしません"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    deform_level: bpy.props.IntProperty(
        name="変形の精度",
        description=(
            "変形を読み取るプロキシの細分化レベルです。高いほど曲げたときの形が正確になり、"
            "再生は重くなります"
        ),
        default=2,
        min=0,
        max=4,
        update=_mark_dirty_update,
    )

    live_update: bpy.props.BoolProperty(
        name="自動更新",
        description=(
            "編集モードを抜けたときにメッシュが変更されていれば、自動で再生成します。"
            "上記の設定を変更したときも再生成します。スカルプトモードなど編集モード以外での変更や"
            "前段のモディファイアの変更では再生成しないため、その場合は「生成 / 更新」を"
            "実行してください"
        ),
        default=False,
        update=_mark_dirty_update,
    )


def get_default_node_group():
    """既定のRM_SubdivisionSurfaceノードグループを名前で解決する。見つからなければNone。"""
    return bpy.data.node_groups.get(DEFAULT_NODE_GROUP_NAME)


classes = (L0CxRMNodeInputValue, L0CxRMAdaptiveSubdivSettings)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.rm_adaptive_subdiv = bpy.props.PointerProperty(type=L0CxRMAdaptiveSubdivSettings)


def unregister():
    del bpy.types.Object.rm_adaptive_subdiv
    _remove_range_properties()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
