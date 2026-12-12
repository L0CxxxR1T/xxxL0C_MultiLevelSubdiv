"""Multi-level Subdivision の設定を保持する PropertyGroup。"""

import bpy

# 面属性による可変レベル分割で使う属性名（仕様上ハードコード、ソケット化しない）
LEVEL_ATTR_NAME = "subdivision_level"
# 「指定なし」の値。基準レベルになる
LEVEL_NONE = -1

# 辺ごとの細分化レベルの上書き（Edge / Int）。その辺に沿った分割数を 2^値 までに抑える。
# 0 は「この辺は分割しない」。負の値は上書きなし
EDGE_LEVEL_ATTR_NAME = "subdivision_level_edge"
EDGE_LEVEL_NONE = -1

# エンジンを「ノードグループ」へ切り替えたときに最初に選ぶグループの名前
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


# 範囲付きの表示用プロパティ。(型, 最小, 最大, サブタイプ) -> XXXL0CNodeInputValue 上のプロパティ名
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
    setattr(XXXL0CNodeInputValue, name, prop)
    _range_properties[key] = name
    return name


def range_property_name(socket):
    """用意済みの表示用プロパティ名を返す(描画用。無ければ None)。"""
    key = _range_key(socket)
    return _range_properties.get(key) if key is not None else None


def _remove_range_properties():
    for name in _range_properties.values():
        if hasattr(XXXL0CNodeInputValue, name):
            delattr(XXXL0CNodeInputValue, name)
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
    node_group = obj.xxxl0c_multi_level_subdiv.node_group if obj is not None else None
    names = get_menu_socket_items(node_group, self.name)
    items = [(name, name, "") for name in names] or [("", "(No options)", "")]
    _menu_items_cache[(node_group.name if node_group else "", self.name)] = items
    return items


def _menu_value_get(self):
    obj = self.id_data
    names = get_menu_socket_items(obj.xxxl0c_multi_level_subdiv.node_group, self.name)
    return names.index(self.menu_name) if self.menu_name in names else 0


def _menu_value_set(self, value):
    obj = self.id_data
    names = get_menu_socket_items(obj.xxxl0c_multi_level_subdiv.node_group, self.name)
    if 0 <= value < len(names):
        self.menu_name = names[value]


class XXXL0CNodeInputValue(bpy.types.PropertyGroup):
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
    # RM のノードグループが無いファイルでもすぐ使えるよう、未設定なら標準ノードを選ぶ
    if self.enabled and self.node_group is None:
        from .standard_group import ensure_standard_node_group
        self.node_group = ensure_standard_node_group()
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


class XXXL0CMultiLevelSubdivSettings(bpy.types.PropertyGroup):
    enabled: bpy.props.BoolProperty(
        name="Enabled",
        description="Use multi-level subdivision on this object",
        default=False,
        update=_on_enabled_update,
    )

    node_group: bpy.props.PointerProperty(
        name="Node Group",
        description="Geometry Nodes group used to subdivide each region",
        type=bpy.types.NodeTree,
        poll=_default_node_group_poll,
        update=_on_node_group_update,
    )

    engine: bpy.props.EnumProperty(
        name="Subdivision Engine",
        description="Node used to subdivide each region",
        items=[
            ('NODE_GROUP', "Node Group", "Subdivide with the specified Geometry Nodes group"),
            (
                'STANDARD', "Built-in Node",
                (
                    "Subdivide with Blender's Subdivision Surface node. A wrapper node group is "
                    "created automatically"
                ),
            ),
        ],
        get=_engine_get,
        set=_engine_set,
    )

    node_inputs: bpy.props.CollectionProperty(type=XXXL0CNodeInputValue)

    base_level: bpy.props.IntProperty(
        name="Base Level",
        description=(
            "Level for faces that have no subdivision_level value or a negative one. A "
            "value of 0 keeps the original face and does not use the base level"
        ),
        default=1,
        min=0,
        max=6,
        update=_mark_dirty_update,
    )

    output_object: bpy.props.PointerProperty(
        name="Result Helper",
        description=(
            "Internal object that holds the generated result. It is not linked to any "
            "collection and is shown through a modifier on the original object. You do not "
            "need to change this"
        ),
        type=bpy.types.Object,
    )

    stitch_boundary: bpy.props.BoolProperty(
        name="Stitch Boundaries",
        description=(
            "Snap and stitch the boundaries between regions of different levels. When off, "
            "the separate results are only joined (for debugging)"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    boundary_method: bpy.props.EnumProperty(
        name="Boundary Method",
        description="Which side changes its topology to connect a boundary between different levels",
        items=[
            (
                'DISSOLVE_HIGH',
                "Simplify High Side",
                (
                    "Dissolve the extra boundary points on the high level side and keep the low "
                    "level faces as quads. Triangles line up evenly along the boundary, so thin "
                    "triangles are less likely"
                ),
            ),
            (
                'SUBDIVIDE_LOW',
                "Divide Low Side",
                (
                    "Divide the boundary edges on the low level side to match the points on the "
                    "high level side. Low level faces become n-gons, and triangulating them can "
                    "create thin triangles or fans"
                ),
            ),
        ],
        default='DISSOLVE_HIGH',
        update=_mark_dirty_update,
    )

    triangulate_boundary: bpy.props.BoolProperty(
        name="Triangulate Boundaries",
        description="Triangulate the boundary faces that became n-gons by stitching",
        default=True,
        update=_mark_dirty_update,
    )

    weld_boundary_uv: bpy.props.BoolProperty(
        name="Weld Boundary UVs",
        description=(
            "Match the UVs of vertices on level boundaries to the low level side, so that "
            "textures have no visible seam there. Existing UV seams are kept"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    merge_distance: bpy.props.FloatProperty(
        name="Weld Distance",
        description="Maximum distance for welding boundary vertices",
        default=1e-5,
        min=0.0,
        max=0.1,
        precision=6,
        update=_mark_dirty_update,
    )

    context_skirt_rings: bpy.props.IntProperty(
        name="Context Skirt Rings",
        description=(
            "Number of rings of neighboring faces to include while a region is subdivided, "
            "so that its shape near the boundary matches the whole mesh. The extra faces "
            "are removed afterwards. 0 disables this"
        ),
        default=2,
        min=0,
        max=5,
        update=_mark_dirty_update,
    )

    transition_buffer_rings: bpy.props.IntProperty(
        name="Transition Rings",
        description=(
            "Experimental. Number of rings on the low level side that blend from the high "
            "level shape to the low level shape. Can create non-manifold geometry or "
            "degenerate triangles near poles. 0 disables this"
        ),
        default=0,
        min=0,
        max=5,
        update=_mark_dirty_update,
    )





    smooth_seam: bpy.props.BoolProperty(
        name="Smooth Seam Offsets",
        description=(
            "Spread the position correction made at the boundary over several rings inward "
            "to soften visible steps"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    smooth_seam_rings: bpy.props.IntProperty(
        name="Seam Rings",
        description="Number of rings on the low level side that receive the position correction",
        default=3,
        min=1,
        max=10,
        update=_mark_dirty_update,
    )

    smooth_seam_factor: bpy.props.FloatProperty(
        name="Falloff",
        description="Factor applied to the correction at each ring. Smaller values fade out sooner",
        default=0.6,
        min=0.0,
        max=1.0,
        update=_mark_dirty_update,
    )

    edit_preview: bpy.props.BoolProperty(
        name="Edit Mode Preview",
        description=(
            "In Edit Mode, show the whole cage subdivided at the base level instead of the "
            "generated result, which is not updated while editing. When off, only the cage "
            "is shown"
        ),
        default=True,
        update=_sync_edit_preview_update,
    )

    level_overlay: bpy.props.BoolProperty(
        name="Level Colors",
        description=(
            "In Edit Mode, color faces by level and draw edge overrides as thick lines. "
            "Faces without a level of their own are drawn fainter. Hidden together with "
            "the viewport overlays"
        ),
        default=True,
        update=_overlay_redraw_update,
    )

    level_overlay_opacity: bpy.props.FloatProperty(
        name="Opacity",
        description="Opacity of the level colors",
        default=0.35,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
        update=_overlay_redraw_update,
    )

    follow_deformation: bpy.props.BoolProperty(
        name="Follow Deformation",
        description=(
            "Make the result follow shape keys and the modifiers above it, such as "
            "Armature, on every frame. This makes playback slightly slower. Has no effect "
            "on objects without shape keys or modifiers above"
        ),
        default=True,
        update=_mark_dirty_update,
    )

    deform_level: bpy.props.IntProperty(
        name="Deform Accuracy",
        description=(
            "Subdivision level of the proxy used to read the deformation. Higher values "
            "follow bends more accurately but play back slower"
        ),
        default=2,
        min=0,
        max=4,
        update=_mark_dirty_update,
    )

    live_update: bpy.props.BoolProperty(
        name="Auto Update",
        description=(
            "Regenerate when you leave Edit Mode after changing the mesh, or when you "
            "change a setting. Sculpting and changes to the modifiers above are not "
            "detected, so use Generate / Update after those"
        ),
        default=False,
        update=_mark_dirty_update,
    )


def get_default_node_group():
    """エンジンが「ノードグループ」のときの既定グループを名前で解決する。見つからなければNone。"""
    return bpy.data.node_groups.get(DEFAULT_NODE_GROUP_NAME)


classes = (XXXL0CNodeInputValue, XXXL0CMultiLevelSubdivSettings)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.xxxl0c_multi_level_subdiv = bpy.props.PointerProperty(type=XXXL0CMultiLevelSubdivSettings)


def unregister():
    del bpy.types.Object.xxxl0c_multi_level_subdiv
    _remove_range_properties()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
