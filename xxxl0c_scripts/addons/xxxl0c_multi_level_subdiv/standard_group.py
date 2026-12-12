"""標準の Subdivision Surface ノードを細分化本体として使うためのラッパーグループ。

アドオンは細分化グループに「Level(または Viewport / Render)入力を持つノードグループ」を
求めるので、標準ノードをそのまま包んだグループを自動生成して差し込む。クリースは
RM_SubdivisionSurface と同じく、メッシュの crease_edge / crease_vert 属性に掛ける強度として
外に出す(標準ノードのクリース入力は、繋がないと0になりメッシュのクリースが効かない)。
"""

import bpy
from bpy.app.translations import pgettext_rpt as rpt_

STANDARD_NODE_GROUP_NAME = "xxxL0C_MultiLevelSubdiv_Standard"

# 自動生成したグループの印と構成の版。版が違えば組み直す
_MARK_KEY = "_xxxl0c_standard"
_VERSION = 1

# 標準ノードの Menu 入力の選択肢。ノード側の選択肢は Python から列挙できないため、
# Menu Switch で同じ名前の項目を並べて外に出す(設定できなければ組み立て時にエラーにする)
_MENU_SOCKETS = (
    ("UV", "UV Smooth", (
        "None", "Keep Corners", "Keep Corners, Junctions",
        "Keep Corners, Junctions, Concave", "Keep Boundaries", "All",
    ), "Keep Boundaries"),
    ("Boundary", "Boundary Smooth", ("Keep Corners", "All"), "All"),
)

_CREASE_SOCKETS = (
    ("Edge Crease", "crease_edge"),
    ("Vertex Crease", "crease_vert"),
)


def is_standard_node_group(node_group):
    return node_group is not None and bool(node_group.get(_MARK_KEY))


def _new_socket(node_group, name, socket_type, parent=None, **values):
    socket = node_group.interface.new_socket(name, in_out='INPUT', socket_type=socket_type)
    if parent is not None:
        node_group.interface.move_to_parent(socket, parent, len(parent.interface_items))
    for key, value in values.items():
        setattr(socket, key, value)
    return socket


def _add_menu_switch(node_group, group_input, subdiv, exposed_name, target_name, items, default):
    """Group Input の Menu を、同名の項目を持つ Menu Switch 経由で標準ノードへ繋ぐ。"""
    nodes = node_group.nodes
    links = node_group.links
    switch = nodes.new("GeometryNodeMenuSwitch")
    switch.data_type = 'MENU'
    switch.enum_items.clear()
    for name in items:
        switch.enum_items.new(name)

    target = subdiv.inputs[target_name]
    output = next(socket for socket in switch.outputs if socket.enabled)
    links.new(output, target)
    links.new(group_input.outputs[exposed_name], switch.inputs[0])

    # 項目ごとの入力は、繋ぎ先(標準ノード)の選択肢で値を決める
    for name in items:
        socket = switch.inputs.get(name)
        if socket is None:
            raise RuntimeError(rpt_(
                "Could not create the input for the Menu Switch item '{name}'"
            ).format(name=name))
        try:
            socket.default_value = name
        except TypeError as exc:
            raise RuntimeError(
                rpt_(
                    "'{socket}' of the Subdivision Surface node has no option '{name}' (the "
                    "options may have changed in this version of Blender): {error}"
                ).format(socket=target_name, name=name, error=exc)
            ) from exc

    interface_socket = next(
        item for item in node_group.interface.items_tree
        if item.item_type == 'SOCKET' and item.in_out == 'INPUT' and item.name == exposed_name
    )
    interface_socket.default_value = default
    return switch


def _build(node_group):
    node_group.nodes.clear()
    node_group.interface.clear()
    interface = node_group.interface

    interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    _new_socket(node_group, "Level", 'NodeSocketInt', default_value=1, min_value=0, max_value=6)

    smooth_panel = interface.new_panel("Smooth Control")
    for exposed_name, _target, _items, _default in _MENU_SOCKETS:
        _new_socket(node_group, exposed_name, 'NodeSocketMenu', smooth_panel)
    _new_socket(node_group, "Limit Surface", 'NodeSocketBool', smooth_panel, default_value=True)
    _new_socket(
        node_group, "Quality", 'NodeSocketInt', smooth_panel,
        default_value=3, min_value=1, max_value=10,
    )

    crease_panel = interface.new_panel("Crease Control")
    for exposed_name, _attr in _CREASE_SOCKETS:
        _new_socket(
            node_group, exposed_name, 'NodeSocketFloat', crease_panel,
            default_value=1.0, min_value=0.0, max_value=1.0, subtype='FACTOR',
        )

    nodes = node_group.nodes
    links = node_group.links
    group_input = nodes.new("NodeGroupInput")
    group_input.location = (-700, 0)
    subdiv = nodes.new("GeometryNodeSubdivisionSurface")
    subdiv.location = (0, 0)
    group_output = nodes.new("NodeGroupOutput")
    group_output.location = (240, 0)

    links.new(group_input.outputs["Geometry"], subdiv.inputs["Mesh"])
    links.new(subdiv.outputs[0], group_output.inputs["Geometry"])
    for name in ("Level", "Limit Surface", "Quality"):
        links.new(group_input.outputs[name], subdiv.inputs[name])

    for index, (exposed_name, attr_name) in enumerate(_CREASE_SOCKETS):
        attribute = nodes.new("GeometryNodeInputNamedAttribute")
        attribute.data_type = 'FLOAT'
        attribute.inputs["Name"].default_value = attr_name
        attribute.location = (-460, -260 - index * 180)
        multiply = nodes.new("ShaderNodeMath")
        multiply.operation = 'MULTIPLY'
        multiply.location = (-240, -260 - index * 180)
        links.new(attribute.outputs["Attribute"], multiply.inputs[0])
        links.new(group_input.outputs[exposed_name], multiply.inputs[1])
        links.new(multiply.outputs[0], subdiv.inputs[exposed_name])

    for index, (exposed_name, target_name, items, default) in enumerate(_MENU_SOCKETS):
        switch = _add_menu_switch(
            node_group, group_input, subdiv, exposed_name, target_name, items, default
        )
        switch.location = (-240, 300 - index * 200)

    node_group[_MARK_KEY] = _VERSION


def ensure_standard_node_group():
    """標準ノードのラッパーグループを取得する(無ければ作る / 版が古ければ組み直す)。"""
    node_group = bpy.data.node_groups.get(STANDARD_NODE_GROUP_NAME)
    if node_group is not None and node_group.bl_idname != 'GeometryNodeTree':
        raise RuntimeError(
            rpt_(
                "A node tree named '{name}' exists but is not a Geometry Nodes tree"
            ).format(name=STANDARD_NODE_GROUP_NAME)
        )
    if node_group is None:
        node_group = bpy.data.node_groups.new(STANDARD_NODE_GROUP_NAME, 'GeometryNodeTree')
        _build(node_group)
    elif node_group.get(_MARK_KEY) != _VERSION:
        _build(node_group)
    return node_group
