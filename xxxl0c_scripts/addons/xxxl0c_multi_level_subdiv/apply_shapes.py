"""シェイプキーを保持したまま、可変細分化の結果を元のメッシュへ書き込む。

シェイプごとに生成し直すと、縫合の対応付けや溶接が形によって変わり、頂点の並びが揃わない
ことがある。生成は基準の形で1回だけ行い、各シェイプの形は deform_bind のバインドで求める。
"""

import bmesh
import bpy
import numpy as np
from bpy.app.translations import pgettext_rpt as rpt_

from .core import build_adaptive_mesh
from .deform_bind import evaluate_proxy, positions_from_proxy, remove_binding
from .display import DISPLAY_MODIFIER_NAME
from .gn_eval import TEMP_OBJECT_PREFIX, evaluate_upstream_mesh
from .properties import LEVEL_ATTR_NAME, node_input_overrides

# プロキシは一律に細分化するので、1面だけ高いレベルでも全体が重くなる。変形の精度の上限と揃える
_MAX_BIND_LEVEL = 4


def _upstream_modifiers(obj):
    modifiers = list(obj.modifiers)
    return modifiers[:modifiers.index(obj.modifiers[DISPLAY_MODIFIER_NAME])]


def _is_baked(modifier):
    """適用に含める前段のモディファイアか。アーマチュアはポーズを焼き込まないよう残す。"""
    return modifier.show_viewport and modifier.type != 'ARMATURE'


def _create_rest_object(src_obj):
    """シェイプキーとアーマチュアの変形を外した、評価用の複製を作る。"""
    rest_obj = src_obj.copy()
    rest_obj.name = TEMP_OBJECT_PREFIX + "ApplyTMP"
    rest_obj.data = src_obj.data.copy()
    rest_obj.xxxl0c_multi_level_subdiv.enabled = False
    rest_obj.xxxl0c_multi_level_subdiv.live_update = False
    if rest_obj.data.shape_keys is not None:
        rest_obj.shape_key_clear()
    if rest_obj.parent_type == 'ARMATURE':
        # アーマチュアの子は、モディファイアが無くても変形を受ける
        rest_obj.parent_type = 'OBJECT'
    for modifier in _upstream_modifiers(rest_obj):
        if modifier.type == 'ARMATURE':
            rest_obj.modifiers.remove(modifier)
    return rest_obj


def _bind_level(mesh, settings):
    level = settings.base_level
    attr = mesh.attributes.get(LEVEL_ATTR_NAME)
    if attr is not None and len(attr.data):
        level = max(level, max(item.value for item in attr.data))
    return max(settings.deform_level, min(level, _MAX_BIND_LEVEL))


def _corner_verts(mesh):
    values = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get("vertex_index", values)
    return values


def _shape_positions(context, rest_obj, coords, bound_mesh, level, settings, rest_corners=None):
    """ケージの座標を coords にしたときの (出力頂点の位置, プロキシの面の構成) を返す。

    面の構成が rest_corners と違えばバインドの頂点番号が通用しないので、位置は None にする。
    """
    rest_obj.data.vertices.foreach_set("co", coords)
    rest_obj.data.update()
    upstream = evaluate_upstream_mesh(context, rest_obj)
    try:
        proxy = evaluate_proxy(
            context, upstream if upstream is not None else rest_obj.data, level,
            settings.node_group, node_input_overrides(settings),
        )
    finally:
        if upstream is not None:
            bpy.data.meshes.remove(upstream)
    try:
        corners = _corner_verts(proxy)
        if rest_corners is not None and not np.array_equal(corners, rest_corners):
            return None, corners
        return positions_from_proxy(bound_mesh, proxy), corners
    finally:
        bpy.data.meshes.remove(proxy)


def _build_shapes(context, rest_obj, keys, bound_mesh, level, settings):
    """シェイプキー名 -> 出力頂点の座標(平坦な配列) を返す。"""
    key_coords = {}
    for key in keys.key_blocks:
        coords = np.empty(len(rest_obj.data.vertices) * 3, dtype=np.float32)
        key.data.foreach_get("co", coords)
        key_coords[key.name] = coords

    base = np.empty(len(bound_mesh.vertices) * 3, dtype=np.float32)
    bound_mesh.vertices.foreach_get("co", base)

    rest_coords = key_coords[keys.reference_key.name]
    rest_positions, rest_corners = _shape_positions(
        context, rest_obj, rest_coords, bound_mesh, level, settings
    )
    shapes = {}
    window_manager = context.window_manager
    window_manager.progress_begin(0, len(key_coords))
    try:
        for index, (name, coords) in enumerate(key_coords.items()):
            window_manager.progress_update(index)
            if np.array_equal(coords, rest_coords):
                shapes[name] = base
                continue
            positions, _corners = _shape_positions(
                context, rest_obj, coords, bound_mesh, level, settings, rest_corners
            )
            if positions is None:
                raise RuntimeError(
                    rpt_(
                        "Cannot apply because the modifiers above change the mesh structure in the "
                        "shape key '{name}'. Check settings such as Mirror merge or Weld"
                    ).format(name=name)
                )
            # 差分で足すので、シェイプが動かしていない頂点は基準とぴったり同じ座標になる
            shapes[name] = (base + (positions - rest_positions).ravel()).astype(np.float32)
    finally:
        window_manager.progress_end()
    return shapes


def _write_mesh(mesh, result_mesh, shapes):
    """mesh の中身を result_mesh に入れ替える。

    to_mesh は既存のシェイプキーのデータブロックを残して頂点数だけ合わせるので、値やドライバー、
    他のオブジェクトからの参照がそのまま残る。形は基準の座標で埋まるため、後から書き込む。
    """
    bm = bmesh.new()
    try:
        bm.from_mesh(result_mesh)
        bm.to_mesh(mesh)
    finally:
        bm.free()
    for name, coords in shapes.items():
        mesh.shape_keys.key_blocks[name].data.foreach_set("co", coords)
    mesh.update()


def apply_with_shape_keys(context, src_obj, settings):
    """細分化結果を src_obj のメッシュへ書き込み、(警告のリスト, シェイプキーの数) を返す。

    計算に失敗した場合は RuntimeError を投げ、src_obj には手を付けない。表示用モディファイアの
    片付けは呼び出し側で行うこと。
    """
    keys = src_obj.data.shape_keys
    rest_obj = _create_rest_object(src_obj)
    rest_mesh = rest_obj.data
    result_mesh = None
    try:
        level = None
        if keys is not None:
            coords = np.empty(len(rest_mesh.vertices) * 3, dtype=np.float32)
            keys.reference_key.data.foreach_get("co", coords)
            rest_mesh.vertices.foreach_set("co", coords)
            rest_mesh.update()
            level = _bind_level(rest_mesh, settings)
        result = build_adaptive_mesh(context, rest_obj, settings, bind_level=level)
        result_mesh = result.mesh
        shapes = {}
        if keys is not None:
            shapes = _build_shapes(context, rest_obj, keys, result_mesh, level, settings)
            remove_binding(result_mesh)

        mesh = src_obj.data
        if mesh.users - int(mesh.use_fake_user) > 1:
            # メッシュを共有している他のオブジェクトまで変えないよう、自分専用にする
            result.warnings.append(rpt_(
                "The mesh was shared with other objects, so it was made single-user before "
                "applying"
            ))
            mesh = mesh.copy()
            src_obj.data = mesh
        _write_mesh(mesh, result_mesh, shapes)
        for modifier in _upstream_modifiers(src_obj):
            if _is_baked(modifier):
                src_obj.modifiers.remove(modifier)
        return result.warnings, len(shapes)
    finally:
        bpy.data.objects.remove(rest_obj)
        bpy.data.meshes.remove(rest_mesh)
        if result_mesh is not None:
            bpy.data.meshes.remove(result_mesh)
