"""アーマチュア・シェイプキーなどの変形に生成結果を追従させるためのバインド。

生成結果は生成した瞬間の形で固定されたヘルパーが持つので、そのままでは再生中の変形に
追従しない。毎フレーム作り直すのは重すぎるため、次の方式を取る。

- 生成時: 入力ケージ(変形前)を、生成と同じ細分化グループ・ノード設定で一律に細分化した「プロキシ」を作り、
  出力の各頂点をプロキシ上の最寄りの三角形へバインドする。三角形の3頂点の index と重み、
  それに三角形の局所座標系(補間した頂点法線と辺の向き)で表した位置のずれを頂点属性に焼く
- 表示時: 表示用ノードが毎フレーム、変形後のケージから同じプロキシを作り、バインドから位置を
  組み立て直す(Python は動かない)。ずれを局所座標で持つので、曲げで面が回ってもずれが一緒に回る

プロキシは生成時と表示時で完全に同じ評価になる必要がある。生成と同じ細分化グループで作るので、RM の縮み補正の
ように形に対して非線形な処理もプロキシが拾う(標準ノードのプロキシだと曲げで最大 0.07 ほどずれた)。
"""

import bpy
import numpy as np
from mathutils import bvhtree, geometry
from bpy.app.translations import pgettext_rpt as rpt_

from .gn_eval import TEMP_OBJECT_PREFIX, evaluate_with_node_group

# 出力頂点に焼くバインドの属性名。表示用ノードが読んだあと出力から取り除く
BIND_PREFIX = "xxxl0c_bind_"
BIND_A = BIND_PREFIX + "a"
BIND_B = BIND_PREFIX + "b"
BIND_C = BIND_PREFIX + "c"
BIND_WEIGHTS = BIND_PREFIX + "weights"
BIND_OFFSET = BIND_PREFIX + "offset"
# バインドしたときのプロキシの頂点数。表示時のプロキシと食い違えば(前段の構成が変わった等)追従しない
BIND_COUNT = BIND_PREFIX + "count"

_SRC_FACE_ATTR = "_xxxl0c_adaptive_proxy_src_face"


def needs_binding(src_obj, settings):
    """変形への追従が要るか。シェイプキーか前段のモディファイアがあるときだけバインドする。"""
    if not settings.follow_deformation:
        return False
    keys = src_obj.data.shape_keys
    if keys is not None and len(keys.key_blocks) > 1:
        return True
    from .gn_eval import upstream_modifier_count
    _boundary, count = upstream_modifier_count(src_obj)
    return count > 0


def _frame(positions, normals, tri, weights):
    """三角形上の点と、補間した法線から作る局所座標系 (原点, T, B, N) を返す。

    表示用ノード側(display._add_deform_follow)と同じ手順で計算すること。
    """
    a, b, c = tri
    wa, wb, wc = weights
    origin = positions[a] * wa + positions[b] * wb + positions[c] * wc
    normal = normals[a] * wa + normals[b] * wb + normals[c] * wc
    normal = normal.normalized()
    edge = positions[b] - positions[a]
    tangent = (edge - normal * normal.dot(edge)).normalized()
    bitangent = normal.cross(tangent)
    return origin, tangent, bitangent, normal


def _barycentric(point, a, b, c):
    v0 = b - a
    v1 = c - a
    v2 = point - a
    d00 = v0.dot(v0)
    d01 = v0.dot(v1)
    d11 = v1.dot(v1)
    d20 = v2.dot(v0)
    d21 = v2.dot(v1)
    denom = d00 * d11 - d01 * d01
    if abs(denom) < 1e-20:
        return (1.0, 0.0, 0.0)
    v = (d11 * d20 - d01 * d21) / denom
    w = (d00 * d21 - d01 * d20) / denom
    return (1.0 - v - w, v, w)


def _clear_shape_keys(mesh):
    """mesh のシェイプキーを消し、頂点を元の座標のまま残す。"""
    if mesh.shape_keys is None:
        return
    coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", coords)
    temp_obj = bpy.data.objects.new(TEMP_OBJECT_PREFIX + "KeyClearTMP", mesh)
    try:
        temp_obj.shape_key_clear()
    finally:
        bpy.data.objects.remove(temp_obj)
    mesh.vertices.foreach_set("co", coords)


def evaluate_proxy(context, src_mesh, level, node_group, socket_overrides):
    """src_mesh を生成と同じ細分化グループで level まで一律に細分化したプロキシを返す。

    戻り値の Mesh は呼び出し側が bpy.data.meshes.remove() で解放すること。
    """
    proxy_input = src_mesh.copy()
    try:
        # 複製にはシェイプキーも付いてくる。残すと今の値で変形したプロキシになり、
        # 変形前の形で作った生成結果とずれたままバインドされる
        _clear_shape_keys(proxy_input)
        attr = proxy_input.attributes.get(_SRC_FACE_ATTR) or proxy_input.attributes.new(
            _SRC_FACE_ATTR, 'INT', 'FACE'
        )
        attr.data.foreach_set("value", range(len(proxy_input.polygons)))
        return evaluate_with_node_group(
            context, proxy_input, node_group, level, None, socket_overrides
        )
    finally:
        bpy.data.meshes.remove(proxy_input)


def bind_to_proxy(context, out_mesh, src_mesh, level, vert_src_faces, node_group, socket_overrides):
    """out_mesh の各頂点をプロキシへバインドし、属性として書き込む。

    プロキシは node_group(生成と同じ細分化グループ)を socket_overrides の設定で level まで評価して作る。

    vert_src_faces は出力頂点ごとの「元になったケージ面 index の集合」。最寄りの三角形が
    別の場所(薄い部分の裏側など)を指したときは、元のケージ面から出来た三角形の中で探し直す。
    """
    proxy = evaluate_proxy(context, src_mesh, level, node_group, socket_overrides)

    try:
        positions = [v.co.copy() for v in proxy.vertices]
        normals = [n.vector.copy() for n in proxy.vertex_normals]
        src_attr = proxy.attributes.get(_SRC_FACE_ATTR)
        if src_attr is None:
            raise RuntimeError(rpt_("The source face data was lost while evaluating the proxy"))

        tris = []
        tri_src = []
        tris_by_src = {}
        for poly in proxy.polygons:
            verts = list(poly.vertices)
            src = src_attr.data[poly.index].value
            for i in range(1, len(verts) - 1):
                tris_by_src.setdefault(src, []).append(len(tris))
                tris.append((verts[0], verts[i], verts[i + 1]))
                tri_src.append(src)
        tree = bvhtree.BVHTree.FromPolygons(positions, tris, all_triangles=True)

        count = len(out_mesh.vertices)
        bind_a = [0] * count
        bind_b = [0] * count
        bind_c = [0] * count
        bind_w = [0.0] * (count * 3)
        bind_o = [0.0] * (count * 3)

        for vert in out_mesh.vertices:
            co = vert.co
            _hit, _normal, tri_index, _dist = tree.find_nearest(co)
            allowed = vert_src_faces[vert.index]
            if tri_index is None or (allowed and tri_src[tri_index] not in allowed):
                best = None
                for src in allowed:
                    for candidate in tris_by_src.get(src, ()):
                        a, b, c = (positions[i] for i in tris[candidate])
                        point = geometry.closest_point_on_tri(co, a, b, c)
                        distance = (point - co).length_squared
                        if best is None or distance < best[0]:
                            best = (distance, candidate)
                if best is not None:
                    tri_index = best[1]
            if tri_index is None:
                raise RuntimeError(rpt_("Could not find a face to bind the deformation to"))

            tri = tris[tri_index]
            a, b, c = (positions[i] for i in tri)
            point = geometry.closest_point_on_tri(co, a, b, c)
            weights = _barycentric(point, a, b, c)
            origin, tangent, bitangent, normal = _frame(positions, normals, tri, weights)
            offset = co - origin
            i = vert.index
            bind_a[i], bind_b[i], bind_c[i] = tri
            bind_w[i * 3:i * 3 + 3] = weights
            bind_o[i * 3:i * 3 + 3] = (offset.dot(tangent), offset.dot(bitangent), offset.dot(normal))

        for name, values in ((BIND_A, bind_a), (BIND_B, bind_b), (BIND_C, bind_c)):
            layer = out_mesh.attributes.new(name, 'INT', 'POINT')
            layer.data.foreach_set("value", values)
        out_mesh.attributes.new(BIND_WEIGHTS, 'FLOAT_VECTOR', 'POINT').data.foreach_set("vector", bind_w)
        out_mesh.attributes.new(BIND_OFFSET, 'FLOAT_VECTOR', 'POINT').data.foreach_set("vector", bind_o)
        out_mesh.attributes.new(BIND_COUNT, 'INT', 'POINT').data.foreach_set(
            "value", [len(positions)] * count
        )
    finally:
        bpy.data.meshes.remove(proxy)


def _read_array(collection, field, width, dtype):
    values = np.empty(len(collection) * width, dtype=dtype)
    collection.foreach_get(field, values)
    return values.reshape(-1, width) if width > 1 else values


def _normalized(vectors):
    length = np.linalg.norm(vectors, axis=1, keepdims=True)
    return np.divide(vectors, length, out=np.zeros_like(vectors), where=length > 1e-12)


def positions_from_proxy(bound_mesh, proxy):
    """bound_mesh に焼いたバインドと変形後の proxy から、各頂点の位置 (N, 3) を組み立てる。

    計算手順は _frame と同じにすること。
    """
    attributes = bound_mesh.attributes
    a, b, c = (
        _read_array(attributes[name].data, "value", 1, np.int32) for name in (BIND_A, BIND_B, BIND_C)
    )
    weights = _read_array(attributes[BIND_WEIGHTS].data, "vector", 3, np.float32).astype(np.float64)
    offset = _read_array(attributes[BIND_OFFSET].data, "vector", 3, np.float32).astype(np.float64)
    positions = _read_array(proxy.vertices, "co", 3, np.float32).astype(np.float64)
    normals = _read_array(proxy.vertex_normals, "vector", 3, np.float32).astype(np.float64)

    def weighted(values):
        return values[a] * weights[:, 0:1] + values[b] * weights[:, 1:2] + values[c] * weights[:, 2:3]

    normal = _normalized(weighted(normals))
    edge = positions[b] - positions[a]
    tangent = _normalized(edge - normal * np.sum(normal * edge, axis=1, keepdims=True))
    bitangent = np.cross(normal, tangent)
    return (
        weighted(positions)
        + tangent * offset[:, 0:1] + bitangent * offset[:, 1:2] + normal * offset[:, 2:3]
    )


def remove_binding(mesh):
    """焼いたバインドの属性を取り除く。"""
    names = [attr.name for attr in mesh.attributes if attr.name.startswith(BIND_PREFIX)]
    for name in names:
        mesh.attributes.remove(mesh.attributes[name])


def has_binding(mesh):
    return mesh is not None and mesh.attributes.get(BIND_COUNT) is not None
