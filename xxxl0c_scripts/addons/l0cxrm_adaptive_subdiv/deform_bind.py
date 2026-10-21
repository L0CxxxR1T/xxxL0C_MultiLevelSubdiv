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
from mathutils import bvhtree, geometry

from .gn_eval import evaluate_with_node_group

# 出力頂点に焼くバインドの属性名。表示用ノードが読んだあと出力から取り除く
BIND_PREFIX = "l0cxrm_bind_"
BIND_A = BIND_PREFIX + "a"
BIND_B = BIND_PREFIX + "b"
BIND_C = BIND_PREFIX + "c"
BIND_WEIGHTS = BIND_PREFIX + "weights"
BIND_OFFSET = BIND_PREFIX + "offset"
# バインドしたときのプロキシの頂点数。表示時のプロキシと食い違えば(前段の構成が変わった等)追従しない
BIND_COUNT = BIND_PREFIX + "count"

_SRC_FACE_ATTR = "_l0cxrm_adaptive_proxy_src_face"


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


def bind_to_proxy(context, out_mesh, src_mesh, level, vert_src_faces, node_group, socket_overrides):
    """out_mesh の各頂点をプロキシへバインドし、属性として書き込む。

    プロキシは node_group(生成と同じ細分化グループ)を socket_overrides の設定で level まで評価して作る。

    vert_src_faces は出力頂点ごとの「元になったケージ面 index の集合」。最寄りの三角形が
    別の場所(薄い部分の裏側など)を指したときは、元のケージ面から出来た三角形の中で探し直す。
    """
    proxy_input = src_mesh.copy()
    try:
        attr = proxy_input.attributes.get(_SRC_FACE_ATTR) or proxy_input.attributes.new(
            _SRC_FACE_ATTR, 'INT', 'FACE'
        )
        for poly in proxy_input.polygons:
            attr.data[poly.index].value = poly.index
        proxy = evaluate_with_node_group(
            context, proxy_input, node_group, level, None, socket_overrides
        )
    finally:
        bpy.data.meshes.remove(proxy_input)

    try:
        positions = [v.co.copy() for v in proxy.vertices]
        normals = [n.vector.copy() for n in proxy.vertex_normals]
        src_attr = proxy.attributes.get(_SRC_FACE_ATTR)
        if src_attr is None:
            raise RuntimeError("プロキシの評価で元の面の情報が失われました")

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
                raise RuntimeError("変形のバインド先の面が見つかりませんでした")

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


def has_binding(mesh):
    return mesh is not None and mesh.attributes.get(BIND_COUNT) is not None
