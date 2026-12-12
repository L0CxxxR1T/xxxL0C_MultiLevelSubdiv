"""面属性による可変細分化レベルのコア処理。

分離 -> 各領域を既存GNで細分化 -> bmeshで境界を縫合 -> 結合、を行う。
SPEC_face_level_subdivision.md の「実装方式の方針転換」節を参照。

注意: bmesh.ops.* の呼び出しは、その時点で保持しているBMVert/BMEdge/BMFaceの
Pythonラッパー参照を(直接操作していない要素も含めて)無効化することがある。
そのため輪(loop)の情報は生のBMElementではなく **頂点/エッジのindex** で保持し、
使用する直前に毎回 ensure_lookup_table() してから引き直す方式にしている。
"""

from collections import Counter, defaultdict

import bmesh
import bpy
from mathutils import Vector, kdtree
from bpy.app.translations import pgettext_rpt as rpt_

from .deform_bind import bind_to_proxy, needs_binding
from .gn_eval import evaluate_upstream_mesh, evaluate_with_node_group
from .properties import EDGE_LEVEL_ATTR_NAME, LEVEL_ATTR_NAME, node_input_overrides

# 領域分離で生じた境界(=縫合すべきレベル境界)と、口の中のような元々開いていた
# 穴の境界とを区別するための一時エッジ属性名。最終出力には残さない
_SEAM_CANDIDATE_LAYER = "_xxxl0c_adaptive_seam_candidate"

# 遷移帯(高レベル側へ格上げして評価する低レベル面)のリング番号(0=遷移帯でない)を
# 記録する一時フェイス属性名。GN評価後も生き残ることを確認済み。最終出力には残さない
_BUFFER_RING_LAYER = "_xxxl0c_adaptive_buffer_ring"

# 「文脈用スカート」(評価時にだけ隣接レベルの面を巻き込み、評価後に削除する面)かどうかを
# 記録する一時フェイス属性名。GN評価後も生き残ることを確認済み。最終出力には残さない
_SKIRT_LAYER = "_xxxl0c_adaptive_skirt"

# 元メッシュでUVシームだったエッジ(両側の面でUVが食い違うエッジ)を記録する一時エッジ属性名。
# 分離後は片側の面しか残らず判定できなくなるため、分離前に焼いておく。最終出力には残さない
_UV_SEAM_LAYER = "_xxxl0c_adaptive_uv_seam"

# 高レベル側の境界の中間点(溶解して低レベル側と同じ点数にする)を記録する一時頂点属性名。
# index は remove_doubles で振り直されるため、属性でマークしておいて後からまとめて拾う
_DISSOLVE_LAYER = "_xxxl0c_adaptive_dissolve"

# 低レベル側の境界エッジを分割してできた点を記録する一時頂点属性名。溶接後に五角形として
# 残った面を、この点からV字に割る。溶接で相手の点に置き換わっても残るよう、両方に付ける
_SPLIT_APEX_LAYER = "_xxxl0c_adaptive_split_apex"

# 段付き縫合で間引いた境界エッジに、縫合相手から見た実効レベルを記録する一時エッジ属性名。
# 境界ループの抽出時にこの値をループのレベルとして扱う。最終出力には残さない
_STEP_LEVEL_LAYER = "_xxxl0c_adaptive_step_level"

# 領域の境界エッジに、向こう側の面のレベル+1(0=不明)を記録する一時エッジ属性名。
# 1つの領域の境界が別々のレベルの相手と頂点だけで接していると8の字の1本の輪になるため、
# 相手のレベルごとに輪を分けるのに使う。最終出力には残さない
_OTHER_LEVEL_LAYER = "_xxxl0c_adaptive_other_level"

# 評価後の面がどのケージ面から生まれたかを記録する一時フェイス属性名。段付き縫合に
# 失敗したとき、フォールバックさせるケージ面を特定するのに使う。最終出力には残さない
_SRC_FACE_LAYER = "_xxxl0c_adaptive_src_face"

# 評価後のエッジがどのケージ辺の上にあるか(ケージ辺index+1、面の内側に増えたエッジは0)を
# 記録する一時エッジ属性名。辺レベルの上書きで間引く点を探すのに使う。最終出力には残さない
_SRC_EDGE_LAYER = "_xxxl0c_adaptive_src_edge"


class _StepFailed(Exception):
    """段付き縫合ができなかった。faces はフォールバックさせるケージ面index の集合。"""

    def __init__(self, faces, reason):
        super().__init__(reason)
        self.faces = set(faces)
        self.reason = reason


class BuildResult:
    def __init__(self, mesh):
        self.mesh = mesh
        self.warnings = []


class _BoundaryLoop:
    __slots__ = (
        "level", "vert_indices", "edge_indices", "centroid", "src_faces", "closed", "cage_edges",
    )

    def __init__(self, level, vert_indices, edge_indices, centroid, src_faces=frozenset(),
                 closed=True, cage_edges=None):
        self.level = level
        self.vert_indices = vert_indices
        self.edge_indices = edge_indices
        self.centroid = centroid
        # 輪に接する面の元になったケージ面index。段付き縫合の相手を確かめるのに使う
        self.src_faces = src_faces
        # False は両端がメッシュの開いた縁に届く線(グリッドを横切る境界など)
        self.closed = closed
        # edge_indices の各エッジが乗っているケージ辺のindex(不明は -1)
        self.cage_edges = cage_edges if cage_edges is not None else [-1] * len(edge_indices)


def _chain_count(low_count, k, closed):
    """低レベル側の頂点数から、レベル差 k の高レベル側の頂点数を返す。"""
    if closed:
        return low_count * 2 ** k
    return (low_count - 1) * 2 ** k + 1


def _segment_ratio(cage_edge, low_level, high_level, edge_targets):
    """ケージ辺の上で、低レベル側の1区間に高レベル側の区間がいくつ並ぶかを返す。

    辺レベルの上書きがかかった境界の辺では、両側の分割数がそろって1になることがある。
    """
    target = edge_targets.get(cage_edge)
    if target is None:
        return 2 ** (high_level - low_level)
    return 2 ** min(high_level, target) // 2 ** min(low_level, target)


def _expected_high_count(low_loop, high_level, edge_targets):
    """低レベル側の輪と組になる高レベル側の輪の頂点数を返す。"""
    count = sum(
        _segment_ratio(c, low_loop.level, high_level, edge_targets) for c in low_loop.cage_edges
    )
    return count if low_loop.closed else count + 1


def _resolve_face_levels(mesh, base_level):
    """面ごとの実効レベルを返す(index -> level)。

    レベル0は「細分化しない(元メッシュのまま)」という有効な指定として扱う。
    base_levelにフォールバックするのは、属性そのものが無い面と、値が負の面だけ。
    """
    levels = [base_level] * len(mesh.polygons)
    attr = mesh.attributes.get(LEVEL_ATTR_NAME)
    if attr is not None and attr.domain == 'FACE' and attr.data_type == 'INT':
        for poly in mesh.polygons:
            value = attr.data[poly.index].value
            levels[poly.index] = value if value >= 0 else base_level
    return levels


def _resolve_edge_levels(mesh):
    """辺ごとのレベル上書きを返す(index -> level、上書きなしは None)。属性が無ければ None。"""
    attr = mesh.attributes.get(EDGE_LEVEL_ATTR_NAME)
    if attr is None or attr.domain != 'EDGE' or attr.data_type != 'INT':
        return None
    levels = [None] * len(mesh.edges)
    found = False
    for i, item in enumerate(attr.data):
        if item.value >= 0:
            levels[i] = item.value
            found = True
    return levels if found else None


def _plan_edge_overrides(bm_src, edge_levels, face_levels):
    """辺レベルの上書きのうち、実際に効かせるものを決める。

    上書きは指定した辺だけに効かせ、リングの残りの面へは段階的に戻す(_collapse_edge_rows)。
    レベル差1の境界の辺は両側で分割点を減らし、縫合では両側の分割数をそろえて繋ぐ
    (_segment_ratio)。ただし次の辺は扱えないので無視する。
    - 分割点を減らす面が四角以外の辺、非多様体の辺
    - レベル差2以上の境界の辺(段付き縫合が頂点数から間引く列を決めるので、数が合わなくなる)
    - 段階的に戻す向きと直交する向きにも上書きがかかる面の辺(戻す途中の線が消えて面が
      作れない)。この場合は戻す向きの上書きを外し、周りに影響が広がればそれも繰り返し外す

    戻り値は ({ケージ辺index: (上書き後のレベル, 両側の面のレベルの集合)}, 警告のリスト)。
    """
    bm_src.edges.ensure_lookup_table()
    bm_src.faces.ensure_lookup_table()
    targets = {}
    ignored = 0
    for edge in bm_src.edges:
        value = edge_levels[edge.index]
        if value is None or not edge.link_faces:
            continue
        levels = {face_levels[f.index] for f in edge.link_faces}
        if value >= max(levels):
            continue
        if len(edge.link_faces) > 2 or max(levels) - min(levels) > 1 or any(
            len(f.verts) != 4 for f in edge.link_faces if face_levels[f.index] > value
        ):
            ignored += 1
            continue
        targets[edge.index] = value

    conflicts = 0
    changed = True
    while changed:
        changed = False
        for face in bm_src.faces:
            level = face_levels[face.index]
            if len(face.verts) != 4 or level <= 0:
                continue
            edges = [loop.edge.index for loop in face.loops]
            pairs = ((edges[0], edges[2]), (edges[1], edges[3]))
            t = [
                (min(targets.get(a, level), level), min(targets.get(b, level), level))
                for a, b in pairs
            ]
            reduced = [min(pair) < level for pair in t]
            graded = [pair[0] != pair[1] for pair in t]
            if not ((graded[0] and reduced[1]) or (graded[1] and reduced[0])):
                continue
            for direction in (0, 1):
                if not graded[direction]:
                    continue
                for index in pairs[direction]:
                    if targets.pop(index, None) is not None:
                        conflicts += 1
                        changed = True

    warnings = []
    if ignored:
        warnings.append(
            rpt_(
                "Ignored the level override on {count} edges (they touch non-quad faces, "
                "non-manifold geometry or a boundary with a level difference of 2 or more)"
            ).format(count=ignored)
        )
    if conflicts:
        warnings.append(
            rpt_(
                "Ignored the level override on {count} edges (a face has overrides in both "
                "directions and cannot return to normal step by step)"
            ).format(count=conflicts)
        )
    plan = {}
    for index, target in targets.items():
        levels = frozenset(face_levels[f.index] for f in bm_src.edges[index].link_faces)
        plan[index] = (target, levels)
    return plan, warnings


def _row_level(position, level):
    """辺上の position 番目の分割点が、何レベル目の細分化で生まれたかを返す。"""
    exponent = 0
    while position % 2 == 0:
        position //= 2
        exponent += 1
    return level - exponent


def _graded_segments(t_in, t_out, row_level, count):
    """面を横切る分割線のうち、溶かす区間(入ってきた側から数えた番号)を返す。

    低い側の辺から1列進むごとに1段ずつ分割線を戻すので、各列の境目は必ず 1:2 になる。
    """
    low = min(t_in, t_out)
    high = max(t_in, t_out)
    if row_level <= low:
        return range(0)
    if row_level > high:
        return range(count)
    depth = row_level - low
    if t_in < t_out:
        return range(depth)
    return range(count - depth, count)


def _collapse_edge_rows(mesh, targets, level, quad_faces, triangulate=True):
    """評価済みの領域メッシュ(レベル level)で、上書きされた辺に沿った分割点と、そこから
    面を横切る分割線を溶かす。mesh を直接書き換える。

    分割線はリングに沿って隣の面へ続くので、線ごとにリングを辿って面ごとに区間を決める。
    両側の辺が同じだけ上書きされた面では線を丸ごと消し、片側だけの面では上書き側から
    1列ごとに段階的に戻す(_graded_segments)。戻す途中にできる五角形は、triangulate が
    真なら三角形に割る。残る点は細分化後の位置のままなので、シルエットの形は変わらない。
    quad_faces はリングを辿ってよいケージ面(四角面)の index の集合。
    """
    count = 2 ** level
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        src_layer = bm.edges.layers.int.get(_SRC_EDGE_LAYER)
        face_layer = bm.faces.layers.int.get(_SRC_FACE_LAYER)
        if src_layer is None or face_layer is None:
            raise RuntimeError(rpt_(
                "Temporary attributes needed for edge overrides were lost during evaluation"
            ))

        children = defaultdict(list)
        for e in bm.edges:
            if e[src_layer] - 1 in targets:
                children[e[src_layer] - 1].append(e)

        def cage_edge(vert):
            for e in vert.link_edges:
                if e[src_layer] != 0:
                    return e[src_layer] - 1
            return None

        def entry_edges(vert, came_from):
            return [
                e for e in vert.link_edges
                if e[src_layer] == 0 and e is not came_from
                and all(f[face_layer] in quad_faces for f in e.link_faces)
            ]

        def cross_face(vert, first):
            """first から面の中をまっすぐ進み、向かいの辺に着くまでの (区間, 着いた点) を返す。"""
            segments = [first]
            edge = first
            current = edge.other_vert(vert)
            while cage_edge(current) is None:
                if len(current.link_edges) != 4:
                    raise RuntimeError(rpt_("A dividing line ended in the middle of a face"))
                faces = set(edge.link_faces)
                straight = [
                    e for e in current.link_edges
                    if e is not edge and not (set(e.link_faces) & faces)
                ]
                if len(straight) != 1:
                    raise RuntimeError(rpt_("Could not determine where a dividing line continues"))
                edge = straight[0]
                segments.append(edge)
                current = edge.other_vert(current)
            if len(segments) != count:
                raise RuntimeError(rpt_(
                    "The length of a dividing line across a face does not match its level"
                ))
            return segments, current

        dissolve = set()
        walked = set()
        for src, edges in children.items():
            ordered, closed = _order_edge_path(edges)
            if ordered is None or closed or len(ordered) != count + 1:
                raise RuntimeError(rpt_(
                    "Could not order the division points of edge {edge}"
                ).format(edge=src))
            for position in range(1, count):
                row_level = _row_level(position, level)
                if row_level <= targets[src]:
                    continue
                start = ordered[position]
                for first in entry_edges(start, None):
                    if first in walked:
                        continue
                    vert, edge_in, t_in = start, first, targets[src]
                    while True:
                        segments, end = cross_face(vert, edge_in)
                        walked.update(segments)
                        t_out = targets.get(cage_edge(end), level)
                        for k in _graded_segments(t_in, t_out, row_level, count):
                            dissolve.add(segments[k])
                        nxt = entry_edges(end, segments[-1])
                        if end is start or not nxt or nxt[0] in walked:
                            break
                        vert, edge_in, t_in = end, nxt[0], t_out

        if dissolve:
            bmesh.ops.dissolve_edges(bm, edges=list(dissolve), use_verts=True)
            if triangulate:
                # 細分化直後の領域は四角だけなので、ここで5角以上になった面が戻す途中の面
                ngons = [f for f in bm.faces if len(f.verts) > 4]
                if ngons:
                    bmesh.ops.triangulate(
                        bm, faces=ngons, quad_method='BEAUTY', ngon_method='BEAUTY'
                    )
        bm.to_mesh(mesh)
    finally:
        bm.free()


def _build_face_neighbors(bm_src):
    """面index -> 隣接する(エッジを共有する)面indexのリスト、を作る。"""
    bm_src.faces.ensure_lookup_table()
    n = len(bm_src.faces)
    face_neighbors = [[] for _ in range(n)]
    for face in bm_src.faces:
        for edge in face.edges:
            for other in edge.link_faces:
                if other.index != face.index:
                    face_neighbors[face.index].append(other.index)
    return face_neighbors


def _build_vertex_faces(bm_src):
    """頂点ごとに (囲む面index, 開いた縁に接するか, 非多様体か, 両側の面index の組) を返す。"""
    bm_src.verts.ensure_lookup_table()
    groups = []
    for v in bm_src.verts:
        on_open_edge = any(len(e.link_faces) == 1 for e in v.link_edges)
        non_manifold = any(len(e.link_faces) > 2 for e in v.link_edges)
        edge_faces = [
            (e.link_faces[0].index, e.link_faces[1].index)
            for e in v.link_edges if len(e.link_faces) == 2
        ]
        groups.append(([f.index for f in v.link_faces], on_open_edge, non_manifold, edge_faces))
    return groups


def _clamp_level_gaps(levels, vertex_faces, base_level, forced_faces=()):
    """段付き縫合で扱えないレベル差2以上の隣接を、基準レベルへフォールバックさせる。

    差2以上が集まる頂点(非多様体でないもの)のうち、そのまま扱えるのは次の2つ。
    - 辺で接する面同士の差がすべて1以下(L0とL2がL1を挟んで頂点だけで接する等)。
      境界ループを相手のレベルごとに分けて、通常の差1の縫合で繋ぐ
    - 辺で差2以上に接していて、頂点のまわりのレベルがちょうど2種類、一周したときの
      切り替わりが2回だけ(開いた縁の上の頂点は扇が開いているので1回)。段付き縫合で繋ぐ
    それ以外(辺で差2以上に接しつつ3種類以上が集まる、同じレベルの面が角だけで
    接して境界が8の字になる等)は対応が取れず穴が開くので、基準レベルへ落として差を詰める。

    forced_faces は段付き縫合を試して失敗した面で、無条件に基準レベルへ落とす。
    落とす方向は一方通行なので必ず収束する。戻り値は (調整後のレベル, 落とした面index の集合)。
    """
    adjusted = list(levels)
    fallen = set()
    for i in forced_faces:
        if adjusted[i] != base_level:
            adjusted[i] = base_level
            fallen.add(i)

    changed = True
    while changed:
        changed = False
        for faces, on_open_edge, non_manifold, edge_faces in vertex_faces:
            present = {adjusted[i] for i in faces}
            if not present or max(present) - min(present) < 2:
                continue
            if not non_manifold:
                # 辺で接する面同士の差がすべて1以下なら、差2以上は頂点だけの接触。
                # 境界ループを相手のレベルごとに分ければ通常の縫合で繋がる
                if all(abs(adjusted[a] - adjusted[b]) < 2 for a, b in edge_faces):
                    continue
                switches = sum(1 for a, b in edge_faces if adjusted[a] != adjusted[b])
                if len(present) == 2 and switches == (1 if on_open_edge else 2):
                    continue
            for i in faces:
                if adjusted[i] == base_level:
                    continue
                if all(abs(adjusted[i] - adjusted[j]) < 2 for j in faces):
                    continue
                adjusted[i] = base_level
                fallen.add(i)
                changed = True

    return adjusted, fallen


def _compute_skirt_faces(levels, face_neighbors, level, skirt_rings):
    """levelの面集合の境界に隣接する、他レベルの面をskirt_rings分だけ集める。

    領域を分離して単独評価すると、その「切り口」がGeometry Nodesの
    Subdivision Surfaceにとって本物の開いた境界になり、切り口付近(顎や
    後頭部など、境界がたまたま通った場所)の形状が本来の(閉じた全体形状での)
    見え方から目に見えてズレる/折れ曲がることが実測で判明した([[原因]]:
    Catmull-Clarkの境界規則が近傍データの有無で挙動を変えるため)。

    この関数が返す面は、評価時にだけ一時的に巻き込む「文脈用スカート」で、
    評価後に_trim_skirt()で削除する。スカート自体の形状は使い捨てで良く、
    ただ「本物の境界がコア領域から離れた場所に来るように、実在するジオメトリで
    嵩増しする」ことだけが目的。検証: スカート込みで評価した後にスカートを
    除去したコア領域の頂点位置は、同じ面を閉じた全体形状の中で評価した場合と
    完全一致(誤差0)することを確認済み。
    """
    if skirt_rings <= 0:
        return set()

    seed = {
        i for i in range(len(levels))
        if levels[i] != level and any(levels[j] == level for j in face_neighbors[i])
    }
    visited = set(seed)
    current = seed
    ring = 1
    while current and ring < skirt_rings:
        nxt = set()
        for i in current:
            for j in face_neighbors[i]:
                if levels[j] != level and j not in visited:
                    visited.add(j)
                    nxt.add(j)
        current = nxt
        ring += 1

    return visited


def _trim_skirt(mesh):
    """評価済みメッシュから、_SKIRT_LAYERタグの付いた面(文脈用に含めた
    隣接レベルの面)を削除し、コア部分だけを残した新しいMeshを返す。
    タグが無ければ(スカートを使っていなければ)そのまま返す。
    """
    attr = mesh.attributes.get(_SKIRT_LAYER)
    if attr is None:
        return mesh

    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.faces.ensure_lookup_table()
    skirt_layer = bm.faces.layers.int.get(_SKIRT_LAYER)
    if skirt_layer is None:
        bm.free()
        return mesh

    skirt_faces = [f for f in bm.faces if f[skirt_layer] == 1]
    bmesh.ops.delete(bm, geom=skirt_faces, context='FACES')

    trimmed = bpy.data.meshes.new(mesh.name + "_Trimmed")
    bm.to_mesh(trimmed)
    bm.free()
    return trimmed


def _compute_effective_levels(bm_src, face_levels, buffer_rings):
    """遷移帯(境界付近の低レベル面を高レベル側へ格上げして評価する帯)を計算する。

    レベル差1の隣接ペアそれぞれについて、低レベル面のうち高レベル面に隣接する
    ものから buffer_rings 分だけ内側へBFSで広げ、それらの実効評価レベルを
    1段階高く(格上げ)する。格上げされた面は最終的に高レベル側の領域として
    Geometry Nodes評価されるが、後段でその位置を「本来の低レベルでの見え方」
    へ向けて徐々にブレンドすることで、レベル境界の急な段差(スリバー三角形の
    原因)を遷移帯全体になだらかに分散させる。

    戻り値: (effective_level, buffer_ring) の2リスト(どちらも面indexで引く)。
    buffer_ring は 0=遷移帯でない、1..buffer_rings=境界から何リング目か。
    """
    bm_src.faces.ensure_lookup_table()
    n = len(bm_src.faces)
    effective_level = list(face_levels)
    buffer_ring = [0] * n

    if buffer_rings <= 0:
        return effective_level, buffer_ring

    face_neighbors = [[] for _ in range(n)]
    for face in bm_src.faces:
        for edge in face.edges:
            for other in edge.link_faces:
                if other.index != face.index:
                    face_neighbors[face.index].append(other.index)

    levels_present = sorted(set(face_levels))
    for level in levels_present:
        higher = level + 1
        if higher not in levels_present:
            continue

        current_ring_faces = {
            i for i in range(n)
            if face_levels[i] == level
            and any(face_levels[j] == higher for j in face_neighbors[i])
        }
        visited = set(current_ring_faces)

        ring = 1
        while current_ring_faces and ring <= buffer_rings:
            for i in current_ring_faces:
                effective_level[i] = higher
                buffer_ring[i] = ring
            next_ring_faces = set()
            for i in current_ring_faces:
                for j in face_neighbors[i]:
                    if face_levels[j] == level and j not in visited:
                        visited.add(j)
                        next_ring_faces.add(j)
            current_ring_faces = next_ring_faces
            ring += 1

    return effective_level, buffer_ring


def _separate_region_mesh(bm_src, face_indices, name, buffer_ring=None, skirt_face_ids=None,
                          face_levels=None):
    """bm_srcから指定面だけを含む新規Meshを切り出す。

    切り出す前に「削除前の時点で2面に挟まれていたエッジ(=分離によって初めて
    境界になる、本来のレベル境界)」かどうかをエッジ属性としてタグ付けしておく。
    これが無いと、口の中のように元々開いていた穴の縁(1面リンクのエッジ)も
    「境界」として拾ってしまい、無関係な断片同士を縫合しようとして壊れる
    (Suzanneで実際に踏んだ罠)。このタグはGeometry Nodes評価後も生き残ることを確認済み。

    buffer_ring が渡された場合、各面の遷移帯リング番号(0=遷移帯でない)も
    フェイス属性として書き込む(こちらもGeometry Nodes評価後に生き残ることを確認済み)。

    skirt_face_ids が渡された場合、face_indicesのうちそこに含まれる面を
    「文脈用スカート」としてフェイス属性でタグ付けする(評価後に_trim_skirt()で
    削除される)。

    face_levels が渡された場合、スカートを除いた本体と外側の面の境目のエッジに
    「外側の面のレベル+1」を _OTHER_LEVEL_LAYER として書き込む(境界ループを縫合相手の
    レベルごとに分けるのに使う)。
    """
    bm_copy = bm_src.copy()
    bm_copy.faces.ensure_lookup_table()
    bm_copy.faces.index_update()
    bm_copy.edges.ensure_lookup_table()

    seam_layer = bm_copy.edges.layers.int.get(_SEAM_CANDIDATE_LAYER)
    if seam_layer is None:
        seam_layer = bm_copy.edges.layers.int.new(_SEAM_CANDIDATE_LAYER)
    for e in bm_copy.edges:
        e[seam_layer] = 1 if len(e.link_faces) == 2 else 0

    if face_levels is not None:
        core_faces = set(face_indices) - set(skirt_face_ids or ())
        other_layer = bm_copy.edges.layers.int.get(_OTHER_LEVEL_LAYER)
        if other_layer is None:
            other_layer = bm_copy.edges.layers.int.new(_OTHER_LEVEL_LAYER)
        for e in bm_copy.edges:
            outside = [f.index for f in e.link_faces if f.index not in core_faces]
            inside = len(e.link_faces) - len(outside)
            e[other_layer] = face_levels[outside[0]] + 1 if inside == 1 and len(outside) == 1 else 0

    _tag_uv_seam_edges(bm_copy)

    src_face_layer = bm_copy.faces.layers.int.get(_SRC_FACE_LAYER)
    if src_face_layer is None:
        src_face_layer = bm_copy.faces.layers.int.new(_SRC_FACE_LAYER)
    for f in bm_copy.faces:
        f[src_face_layer] = f.index

    src_edge_layer = bm_copy.edges.layers.int.get(_SRC_EDGE_LAYER)
    if src_edge_layer is None:
        src_edge_layer = bm_copy.edges.layers.int.new(_SRC_EDGE_LAYER)
    for e in bm_copy.edges:
        e[src_edge_layer] = e.index + 1

    if buffer_ring is not None:
        ring_layer = bm_copy.faces.layers.int.get(_BUFFER_RING_LAYER)
        if ring_layer is None:
            ring_layer = bm_copy.faces.layers.int.new(_BUFFER_RING_LAYER)
        for f in bm_copy.faces:
            f[ring_layer] = buffer_ring[f.index]

    if skirt_face_ids is not None:
        skirt_layer = bm_copy.faces.layers.int.get(_SKIRT_LAYER)
        if skirt_layer is None:
            skirt_layer = bm_copy.faces.layers.int.new(_SKIRT_LAYER)
        for f in bm_copy.faces:
            f[skirt_layer] = 1 if f.index in skirt_face_ids else 0

    keep = set(face_indices)
    faces_to_delete = [f for f in bm_copy.faces if f.index not in keep]
    bmesh.ops.delete(bm_copy, geom=faces_to_delete, context='FACES')

    region_mesh = bpy.data.meshes.new(name)
    bm_copy.to_mesh(region_mesh)
    bm_copy.free()
    return region_mesh


def _blend_buffer_positions(bm_all, face_range_start, buffer_rings, lowres_mesh):
    """遷移帯(格上げして高レベルで評価した面)の頂点を、低レベルでの見え方へ向けて
    リング番号に応じた比率でブレンドする。

    格上げ面のリング番号(_BUFFER_RING_LAYER、GN評価を経ても面ごとに保持されている)を
    頂点に伝播(隣接面の平均)させ、リングが深いほど(=低レベル領域に近いほど)
    lowres_mesh(同じ遷移帯だけを本来の低レベルで評価した参照メッシュ)の対応点へ
    近づける。リング0(遷移帯でない、本物の高レベル面)の頂点は変更しない。
    """
    ring_layer = bm_all.faces.layers.int.get(_BUFFER_RING_LAYER)
    if ring_layer is None:
        return

    bm_all.faces.ensure_lookup_table()
    bm_all.verts.ensure_lookup_table()

    vert_ring_sum = {}
    vert_ring_count = {}
    for f in bm_all.faces[face_range_start:]:
        ring = f[ring_layer]
        if ring <= 0:
            continue
        for v in f.verts:
            vert_ring_sum[v] = vert_ring_sum.get(v, 0) + ring
            vert_ring_count[v] = vert_ring_count.get(v, 0) + 1

    if not vert_ring_sum:
        return

    lowres_positions = [v.co for v in lowres_mesh.vertices]
    if not lowres_positions:
        return
    tree = kdtree.KDTree(len(lowres_positions))
    for i, co in enumerate(lowres_positions):
        tree.insert(co, i)
    tree.balance()

    for v, ring_sum in vert_ring_sum.items():
        avg_ring = ring_sum / vert_ring_count[v]
        # リングが深い(=低レベル領域に近い)ほど低解像度側へ強く寄せる。
        # ring==buffer_ringsでほぼ1.0(低解像度側の位置)、ring→0で0(高解像度側のまま)
        pull_to_low = min(1.0, avg_ring / buffer_rings)
        low_co, _index, _dist = tree.find(v.co)
        v.co = v.co.lerp(low_co, pull_to_low)


# 同じUV値とみなす許容誤差。UVシーム由来の別の値とは桁違いに離れているので、
# 判定そのものは緩くて構わない
_UV_EPSILON = 1e-6

# 境界UVの周回方向の平滑化(Taubin)。反復回数は理想形との比較で決めた値
_SEAM_UV_SMOOTH_ITERATIONS = 8
_SEAM_UV_SMOOTH_LAMBDA = 0.5
_SEAM_UV_SMOOTH_MU = -0.53


def _corner_uv(face, vert, uv_layer):
    """faceのvertにあたるコーナーのUVを返す。無ければNone。"""
    for loop in face.loops:
        if loop.vert is vert:
            return loop[uv_layer].uv
    return None


def _tag_uv_seam_edges(bm):
    """両側の面でUVが食い違うエッジ(UVシーム)にタグを付ける。

    領域を分離すると境界エッジの片側の面が失われ、そこが元からUVシームだったのか、
    レベル差でUVがずれただけなのかを後から区別できなくなる。分離前のこの時点で
    焼いておく(Geometry Nodes評価を経ても子エッジへ伝播することを確認済み)。
    """
    layer = bm.edges.layers.int.get(_UV_SEAM_LAYER)
    if layer is None:
        layer = bm.edges.layers.int.new(_UV_SEAM_LAYER)

    uv_layers = list(bm.loops.layers.uv.values())
    for e in bm.edges:
        if not uv_layers or len(e.link_faces) != 2:
            e[layer] = 0
            continue
        face_a, face_b = e.link_faces
        seam = 0
        for uv_layer in uv_layers:
            for v in e.verts:
                uv_a = _corner_uv(face_a, v, uv_layer)
                uv_b = _corner_uv(face_b, v, uv_layer)
                if uv_a is None or uv_b is None:
                    continue
                if abs(uv_a.x - uv_b.x) > _UV_EPSILON or abs(uv_a.y - uv_b.y) > _UV_EPSILON:
                    seam = 1
                    break
            if seam:
                break
        e[layer] = seam


def _on_uv_seam_boundary(vert, seam_layer):
    """その頂点で、レベル境界のエッジが元からUVシームだったかを返す。

    Trueの頂点では両側のUVが食い違っていて当然なので、揃えてはいけない
    (揃えるとUVシームが潰れて島が繋がってしまう)。
    """
    if seam_layer is None:
        return False
    return any(len(e.link_faces) == 1 and e[seam_layer] == 1 for e in vert.link_edges)


def _distinct_loop_uvs(vert, uv_layer):
    """頂点まわりのループUVから、重複を除いた値のリストを作る。"""
    values = []
    for loop in vert.link_loops:
        uv = loop[uv_layer].uv
        if any(abs(uv.x - v.x) <= _UV_EPSILON and abs(uv.y - v.y) <= _UV_EPSILON for v in values):
            continue
        values.append(uv.copy())
    return values


def _match_uv_values(src_uvs, dst_uvs):
    """個数の等しいUV値同士を、距離の近い順に1対1で対応付ける。

    UVシームが通る頂点では1頂点が複数のUV値を持つ。レベル差で生じるズレは
    シームで離れた島同士の距離に比べて桁違いに小さいので、近い順に確定すれば
    島を取り違えない。
    """
    candidates = sorted(
        ((dst - src).length_squared, si, di)
        for si, src in enumerate(src_uvs)
        for di, dst in enumerate(dst_uvs)
    )
    used_src = set()
    used_dst = set()
    mapping = []
    for _distance, si, di in candidates:
        if si in used_src or di in used_dst:
            continue
        used_src.add(si)
        used_dst.add(di)
        mapping.append((dst_uvs[di], src_uvs[si]))
    return mapping


def _weld_seam_uvs(bm_all, vert_pairs):
    """縫合で重なる2頂点のループUVを揃える。

    同じ元頂点でも、細分化レベルが違うとUVの補間量が変わって値が微妙にずれる。
    位置は remove_doubles で溶接されるがループUVはそれぞれの値を保つため、
    レベル境界だけUVが割れて残る(テクスチャに継ぎ目が出る)。ここで低レベル側
    (元のUVがそのまま残っている側)を基準に高レベル側の値を書き換えて揃える。

    UVシームが通る頂点は両側が複数のUV値を持つので、近い順に1対1で対応付ける。
    値の個数が食い違う頂点(片側にしか島の片方が無い等)は対応が決められないため
    触らずに残す。元からUVシームが通っていたレベル境界(_UV_SEAM_LAYER)も対象外。呼び出し側は、bmesh.ops を挟んでいない有効なBMVert参照を渡すこと。
    """
    uv_layers = list(bm_all.loops.layers.uv.values())
    if not uv_layers:
        return

    seam_layer = bm_all.edges.layers.int.get(_UV_SEAM_LAYER)
    targets = [
        (src_vert, dst_vert) for src_vert, dst_vert in vert_pairs
        if not _on_uv_seam_boundary(src_vert, seam_layer)
    ]

    for layer in uv_layers:
        for src_vert, dst_vert in targets:
            src_uvs = _distinct_loop_uvs(src_vert, layer)
            dst_uvs = _distinct_loop_uvs(dst_vert, layer)
            if not src_uvs or len(src_uvs) != len(dst_uvs):
                continue
            mapping = _match_uv_values(src_uvs, dst_uvs)
            for loop in dst_vert.link_loops:
                uv = loop[layer].uv
                for dst_uv, src_uv in mapping:
                    if abs(uv.x - dst_uv.x) <= _UV_EPSILON and abs(uv.y - dst_uv.y) <= _UV_EPSILON:
                        loop[layer].uv = src_uv
                        break


def _single_loop_uv(vert, layer):
    """頂点まわりのループUVが1つの値に揃っていればそれを返す。そうでなければNone。"""
    values = _distinct_loop_uvs(vert, layer)
    return values[0] if len(values) == 1 else None


def _taubin_chain(values, movable, closed):
    """UV列を Taubin 平滑化する。movable が False の点は動かさない。"""
    n = len(values)
    current = [uv.copy() for uv in values]
    for _ in range(_SEAM_UV_SMOOTH_ITERATIONS):
        for factor in (_SEAM_UV_SMOOTH_LAMBDA, _SEAM_UV_SMOOTH_MU):
            updated = list(current)
            for i in range(n):
                if not movable[i]:
                    continue
                if not closed and (i == 0 or i == n - 1):
                    continue
                prev_uv = current[(i - 1) % n]
                next_uv = current[(i + 1) % n]
                updated[i] = current[i] + ((prev_uv + next_uv) * 0.5 - current[i]) * factor
            current = updated
    return current


def _blend_seam_uvs(bm_all, ring, closed=True):
    """レベル境界のUVを、高レベル側の値に低レベル側とのズレを均して足した値で揃える。

    低レベル側は細分化が1回少ないので、境界のUVは粗い多角形(角は低レベルの値、
    間は直線補間)になる。位置は高レベル側の滑らかな曲線に合わせているため、
    低レベル側の値へ揃えるだけだとUVが境界沿いにジグザグし、テクスチャが波打つ。
    UVそのものを均すと実際の角まで丸まるので、滑らかな高レベル側の値を土台にし、
    低レベル側とのズレ(2階差分程度の小さな量)だけを Taubin 平滑化して足し戻す。

    ring は最終的に残る境界を周回順に並べた (低レベル側, 高レベル側) の頂点ペア。
    _weld_seam_uvs より前に呼ぶ。どちらかのUVが1つに決まらない点(UVシームが通る点)と
    元からUVシームだった点は触らず、_weld_seam_uvs に任せる。平滑化はそこで区切った
    区間ごとに行い、区間の両端はズレをそのまま残す(=低レベル側の値)。closed=False の
    ときは ring の両端もメッシュの縁なので、同じく止めておく。
    """
    uv_layers = list(bm_all.loops.layers.uv.values())
    if not uv_layers or len(ring) < 3:
        return

    seam_layer = bm_all.edges.layers.int.get(_UV_SEAM_LAYER)
    n = len(ring)
    for layer in uv_layers:
        high_uvs = []
        offsets = []
        movable = []
        for src_vert, dst_vert in ring:
            low_uv = _single_loop_uv(src_vert, layer)
            high_uv = _single_loop_uv(dst_vert, layer)
            ok = (
                low_uv is not None
                and high_uv is not None
                and not _on_uv_seam_boundary(src_vert, seam_layer)
            )
            high_uvs.append(high_uv if ok else None)
            offsets.append(low_uv - high_uv if ok else None)
            movable.append(ok)

        smoothed = list(offsets)
        if closed and all(movable):
            smoothed = _taubin_chain(offsets, movable, closed=True)
        elif any(movable):
            # 触らない点(と開いた線の両端)で区切った区間ごとに、両端を止めて平滑化する
            if closed:
                start = movable.index(False)
                order = [(start + step) % n for step in range(1, n + 1)]
            else:
                order = list(range(n)) + [None]
            chain = []
            for i in order:
                if i is not None and movable[i]:
                    chain.append(i)
                    continue
                if len(chain) > 2:
                    result = _taubin_chain(
                        [offsets[j] for j in chain], [True] * len(chain), closed=False
                    )
                    for j, offset in zip(chain, result):
                        smoothed[j] = offset
                chain = []

        for i, (src_vert, dst_vert) in enumerate(ring):
            if not movable[i]:
                continue
            uv = high_uvs[i] + smoothed[i]
            for vert in (src_vert, dst_vert):
                for loop in vert.link_loops:
                    loop[layer].uv = uv


def _extract_boundary_loops(bm_all, edge_range_start, level):
    """bm_allに直近で追加された領域の境界エッジを、連結成分(輪)ごとにまとめて返す。

    呼び出し時点のBMVert/BMEdgeからindexと座標だけを取り出して保持する
    (このあと他領域の追加やbmesh.ops呼び出しで参照が無効化されるため)。
    """
    # from_mesh()で追加した要素は、ensure_lookup_table()だけでは.indexが
    # 追加元メッシュ側の古い値のまま残ることがある(実測済みの罠。index_update()で
    # 明示的に振り直す必要がある)。これを怠ると異なる領域の頂点同士でindexが
    # 衝突し、境界ループの対応付けが壊れる
    bm_all.verts.ensure_lookup_table()
    bm_all.verts.index_update()
    bm_all.edges.ensure_lookup_table()
    bm_all.edges.index_update()

    # 元々開いていた穴(口など)の縁は縫合対象から除外する。タグが無い場合
    # (レイヤーが無い異常系)は安全側に倒してすべて縫合対象として扱う
    seam_layer = bm_all.edges.layers.int.get(_SEAM_CANDIDATE_LAYER)
    step_layer = bm_all.edges.layers.int.get(_STEP_LEVEL_LAYER)
    src_layer = bm_all.faces.layers.int.get(_SRC_FACE_LAYER)
    other_layer = bm_all.edges.layers.int.get(_OTHER_LEVEL_LAYER)
    src_edge_layer = bm_all.edges.layers.int.get(_SRC_EDGE_LAYER)
    region_boundary_edges = {
        e for e in bm_all.edges[edge_range_start:]
        if len(e.link_faces) == 1 and (seam_layer is None or e[seam_layer] == 1)
    }

    # set をそのまま辿ると輪の生成順・頂点の並びが実行ごとに変わり、後段の
    # _match_loops の結果まで変わってしまう(同じ入力で結果が揺れる原因だった)。
    # index 順に固定して決定的にする
    visited = set()
    loops = []
    for start_edge in sorted(region_boundary_edges, key=lambda e: e.index):
        if start_edge in visited:
            continue
        stack = [start_edge]
        component_edges = []
        component_verts = set()
        visited.add(start_edge)
        while stack:
            edge = stack.pop()
            component_edges.append(edge)
            component_verts.update(edge.verts)
            for vert in edge.verts:
                for linked_edge in sorted(vert.link_edges, key=lambda e: e.index):
                    if linked_edge in visited or linked_edge not in region_boundary_edges:
                        continue
                    # 向こう側のレベルが違う境界は別の輪にする(頂点だけで接する8の字を分ける)
                    if other_layer is not None and linked_edge[other_layer] != edge[other_layer]:
                        continue
                    visited.add(linked_edge)
                    stack.append(linked_edge)

        vert_list = sorted(component_verts, key=lambda v: v.index)
        component_edges.sort(key=lambda e: e.index)
        centroid = sum((v.co for v in vert_list), Vector((0.0, 0.0, 0.0))) / len(vert_list)
        # 段付き縫合で間引いた輪は、縫合相手から見て1段上のレベルとして扱う
        loop_level = level
        if step_layer is not None and component_edges[0][step_layer] > 0:
            loop_level = component_edges[0][step_layer]
        src_faces = frozenset()
        if src_layer is not None:
            src_faces = frozenset(f[src_layer] for e in component_edges for f in e.link_faces)
        degree = defaultdict(int)
        for e in component_edges:
            for v in e.verts:
                degree[v] += 1
        loops.append(
            _BoundaryLoop(
                level=loop_level,
                vert_indices=[v.index for v in vert_list],
                edge_indices=[e.index for e in component_edges],
                centroid=centroid,
                src_faces=src_faces,
                closed=all(d == 2 for d in degree.values()),
                cage_edges=[
                    e[src_edge_layer] - 1 if src_edge_layer is not None else -1
                    for e in component_edges
                ],
            )
        )
    return loops


def _match_loops(loops, edge_targets):
    """レベル差1の輪同士をマッチングする。返り値は(low, high)のペアのリスト。

    Catmull-Clarkでは輪の頂点数が1レベルごとに厳密に2倍になる(形状に依存しない)ため、
    「頂点数が期待値(2倍、辺レベルの上書きがかかった辺はその分を引く)ちょうどの輪」
    同士を優先する。重心距離だけで選ぶと、
    Suzanneのような左右対称の形状で左側の輪が右側の輪に誤マッチングする
    (実際にバグとして確認済み)ため。

    候補を「頂点数一致を優先 → 重心距離の近い順」で全部並べてから、未使用同士を
    順に確定していく。以前は低レベル側を順に見て早い者勝ちで決めていたが、その
    「順」が境界ループの抽出順(set由来で不定)に依存していたため、同じ入力でも
    マッチング結果が実行ごとに変わり、誤マッチングした輪の頂点が別の輪へ
    引っ張られて形が壊れることがあった。

    レベル差2以上の境界は、事前に _step_down_region で間引いて1段上のレベルの輪にしてある。
    それでも対応先が見つからない輪は warnings に積む。
    """
    warnings = []
    loop_ids = {id(loop): i for i, loop in enumerate(loops)}

    candidates = []
    for low in loops:
        expected = _expected_high_count(low, low.level + 1, edge_targets)
        for high in loops:
            if high.level != low.level + 1:
                continue
            exact = high.closed == low.closed and len(high.vert_indices) == expected
            distance = (high.centroid - low.centroid).length
            # 頂点数一致を最優先し、その中で重心が近い順。最後に index で並びを固定する
            candidates.append(
                (0 if exact else 1, distance, loop_ids[id(low)], loop_ids[id(high)], low, high)
            )

    candidates.sort(key=lambda c: c[:4])

    pairs = []
    used = set()
    inexact_pairs = []
    for exact_rank, _distance, low_id, high_id, low, high in candidates:
        if low_id in used or high_id in used:
            continue
        used.add(low_id)
        used.add(high_id)
        pairs.append((low, high))
        if exact_rank != 0:
            inexact_pairs.append((low, high))

    for low, high in inexact_pairs:
        warnings.append(
            rpt_(
                "No loop with exactly {expected} vertices matches the level {level} boundary "
                "({count} vertices). Used the loop with the nearest center instead ({used} "
                "vertices)"
            ).format(
                level=low.level,
                count=len(low.vert_indices),
                expected=_expected_high_count(low, low.level + 1, edge_targets),
                used=len(high.vert_indices),
            )
        )

    # どのペアにも入らなかった輪は縫合されず、開いた境界として残る。
    # レベル差2以上の隣接(例: レベル0とレベル2が接している)で起きる
    orphans = [loop for loop in loops if loop_ids[id(loop)] not in used]
    if orphans:
        detail = ", ".join(
            rpt_("level {level} ({count} vertices)").format(level=loop.level, count=len(loop.vert_indices))
            for loop in orphans[:3]
        )
        if len(orphans) > 3:
            detail += rpt_(" and more")
        warnings.append(
            rpt_(
                "{count} boundaries have nothing to stitch to ({detail}). They are left open"
            ).format(count=len(orphans), detail=detail)
        )

    return pairs, warnings


def _blend_correction_inward(seed_deltas, rings, falloff, frozen_indices=None):
    """境界(リング0)で生じたスナップ補正量(delta)を、内側へ数リング分だけ
    減衰させながら一方向に伝播させる。

    Laplacian平滑化(反復して隣接頂点の平均に寄せる)は、三角面化で生じた
    不整形なトポロジー上では頂点ごとに寄る量がばらつき、波打つ(ロークさんの
    指摘で判明)。この方式は「隣より1段階内側は、隣の補正量にfalloffを掛けた
    ものを使う」という一方向の拡散を1回だけ行うだけなので、フィードバックが
    起きず波打たない。

    seed_deltas: {BMVert: Vector(補正量)} のdict(リング0、呼び出し時点で有効な参照)。
    frozen_indices: 動かしてはいけない頂点のindex集合。**縫合に関わるすべての境界
    頂点** を渡す。1つの領域が別レベルの領域と2箇所以上で接していると(レベル1の
    領域がレベル0側では高レベル、レベル2側では低レベルになる、など)、片方の境界から
    の伝播がリング数だけ内側へ進んでもう片方の境界に届き、既に位置を合わせた頂点や
    これから合わせる相手の頂点を動かしてしまう。そうなるとマージ距離を超えて
    溶接に失敗し、レベル境界に隙間が残る(実測で確認済み)。
    副作用としてbmesh上の頂点座標を直接書き換える。
    """
    if rings <= 0 or not seed_deltas:
        return

    delta_by_vert = dict(seed_deltas)
    visited = set(seed_deltas.keys())
    frontier = list(seed_deltas.keys())

    for _ in range(rings):
        next_deltas = {}
        next_counts = {}
        for v in frontier:
            d = delta_by_vert[v]
            for e in v.link_edges:
                other = e.other_vert(v)
                if other in visited:
                    continue
                if frozen_indices is not None and other.index in frozen_indices:
                    # 別の境界に到達した。越えて伝播させない(境界の位置は縫合で確定済み)
                    continue
                if other in next_deltas:
                    next_deltas[other] = next_deltas[other] + d
                else:
                    next_deltas[other] = d.copy()
                next_counts[other] = next_counts.get(other, 0) + 1

        if not next_deltas:
            break

        next_frontier = []
        for v, summed in next_deltas.items():
            avg_d = (summed / next_counts[v]) * falloff
            if avg_d.length < 1e-9:
                continue
            v.co = v.co + avg_d
            delta_by_vert[v] = avg_d
            visited.add(v)
            next_frontier.append(v)
        frontier = next_frontier
        if not frontier:
            break


def _loops_are_intact(bm_all, *loops):
    """輪が保持しているindexが、いま bm_all 上で同じ輪を指しているか確かめる。

    輪の情報はBMElementそのものではなくindexで持っているため、途中で要素の並びが
    変わると別のエッジ/頂点を指してしまう。そのまま縫合すると無関係な頂点が
    引っ張られて形が壊れるので、事前に「各エッジの両端が、その輪の頂点集合に
    収まっているか」だけ確認して、崩れていればフォールバックへ回す。
    """
    vert_count = len(bm_all.verts)
    edge_count = len(bm_all.edges)
    for loop in loops:
        vert_set = set(loop.vert_indices)
        if any(i < 0 or i >= vert_count for i in loop.vert_indices):
            return False
        for edge_index in loop.edge_indices:
            if edge_index < 0 or edge_index >= edge_count:
                return False
            v1, v2 = bm_all.edges[edge_index].verts
            if v1.index not in vert_set or v2.index not in vert_set:
                return False
    return True


def _order_closed_loop(vert_indices, edge_indices, bm_all):
    """輪(閉じたループ)の頂点を境界に沿って周回順に並べ替える。

    輪の各頂点が輪内で必ず次数2(2本の境界エッジに接する)である、単純な
    閉曲線であることを前提にしている。極(pole)付近を境界が通ると、1頂点に
    3本以上の境界エッジが集中する分岐点ができ、この前提が崩れることがある
    (Suzanneで実際に発生を確認)。前提が崩れている場合はNoneを返す
    (呼び出し側で最近傍スナップ方式へフォールバックする)。
    """
    bm_all.edges.ensure_lookup_table()
    edges = [bm_all.edges[i] for i in edge_indices]
    adjacency = {}
    for e in edges:
        v1, v2 = e.verts
        adjacency.setdefault(v1.index, []).append((v2.index, e))
        adjacency.setdefault(v2.index, []).append((v1.index, e))

    if any(len(v) != 2 for v in adjacency.values()):
        return None

    start = vert_indices[0]
    ordered = [start]
    visited_edges = set()
    current = start
    while True:
        candidates = [(nxt, e) for nxt, e in adjacency[current] if e not in visited_edges]
        if not candidates:
            break
        nxt, e = candidates[0]
        visited_edges.add(e)
        if nxt == start:
            break
        ordered.append(nxt)
        current = nxt
    return ordered


def _order_open_chain(vert_indices, edge_indices, bm_all):
    """両端のある線の頂点を、index の小さい方の端から順に並べる。分岐があればNone。"""
    bm_all.edges.ensure_lookup_table()
    adjacency = defaultdict(list)
    for i in edge_indices:
        v1, v2 = bm_all.edges[i].verts
        adjacency[v1.index].append(v2.index)
        adjacency[v2.index].append(v1.index)
    ends = sorted(v for v, nbrs in adjacency.items() if len(nbrs) == 1)
    if len(ends) != 2 or any(len(nbrs) > 2 for nbrs in adjacency.values()):
        return None
    ordered = [ends[0]]
    prev = None
    while len(ordered) <= len(adjacency):
        nxt = [v for v in adjacency[ordered[-1]] if v != prev]
        if not nxt:
            break
        prev = ordered[-1]
        ordered.append(nxt[0])
    if len(ordered) != len(adjacency):
        return None
    return ordered


def _order_loop(loop, bm_all):
    if loop.closed:
        return _order_closed_loop(loop.vert_indices, loop.edge_indices, bm_all)
    return _order_open_chain(loop.vert_indices, loop.edge_indices, bm_all)


def _stitch_pair_fallback(bm_all, low_loop, high_loop, stitched_vert_indices, smooth_rings,
                          smooth_falloff, weld_uv=True):
    """低レベル側の輪をcuts分割してから、同じ輪内でのみ最近傍探索して高レベル側に吸着させる(旧方式)。

    輪の周回順が使えない場合(レベル差が1でない、頂点数比が2倍ちょうどでない等)の
    フォールバック。曲率が急な場所では対応点を取り違えやすい(実測済みの弱点)。
    """
    diff = high_loop.level - low_loop.level
    cuts = 2 ** diff - 1

    bm_all.edges.ensure_lookup_table()
    low_edges = [bm_all.edges[i] for i in low_loop.edge_indices]

    new_verts = []
    if cuts > 0:
        op_result = bmesh.ops.subdivide_edges(
            bm_all, edges=low_edges, cuts=cuts, use_grid_fill=False
        )
        # このop呼び出し自体が返す geom_inner は、呼び出し直後であれば有効な参照
        new_verts = [v for v in op_result['geom_inner'] if isinstance(v, bmesh.types.BMVert)]

    # 上のop呼び出しで既存要素の参照は無効化され得るため、indexから引き直す。
    # 新規頂点の.indexも後段で使うため、ensure_lookup_table()に加えてindex_update()も呼ぶ
    bm_all.verts.ensure_lookup_table()
    bm_all.verts.index_update()
    low_verts = [bm_all.verts[i] for i in low_loop.vert_indices] + new_verts
    high_verts = [bm_all.verts[i] for i in high_loop.vert_indices]

    tree = kdtree.KDTree(len(high_verts))
    for i, v in enumerate(high_verts):
        tree.insert(v.co, i)
    tree.balance()

    seed_deltas = {}
    uv_pairs = []
    for v in low_verts:
        co, index, _dist = tree.find(v.co)
        seed_deltas[v] = co - v.co
        v.co = co
        uv_pairs.append((v, high_verts[index]))

    if weld_uv:
        _weld_seam_uvs(bm_all, uv_pairs)

    stitched_vert_indices.update(v.index for v in low_verts)
    stitched_vert_indices.update(v.index for v in high_verts)

    _blend_correction_inward(seed_deltas, smooth_rings, smooth_falloff, stitched_vert_indices)


def _stitch_pair(bm_all, low_loop, high_loop, stitched_vert_indices, smooth_rings,
                 smooth_falloff, warnings, method='DISSOLVE_HIGH', weld_uv=True, edge_targets=None):
    """低レベル側の輪と高レベル側の輪を、周回順の対応付けで縫合する。

    従来は「低レベル側エッジの中点を、空間的に最も近い高レベル頂点へスナップ」
    していたが、曲率が急な場所(耳など)では最近傍が本来の対応点と一致せず、
    ねじれた/極端に細い三角形(スリバー)を生む原因になっていた(実測で確認済み)。

    この方式では両方の輪を周回順(サイクル)に並べ、まず角(低レベル側の元々の
    頂点)だけを最近傍で高レベル側の輪上の位置に対応付ける(角同士はほぼ一致
    しているため信頼できる)。次に、低レベル側の連続する2つの角の間にある
    エッジを分割してできる新頂点は、対応する2つの高レベル位置の「間」に
    輪に沿って挟まっている高レベル頂点へ、位置ではなく順序で対応付ける。
    これにより、曲率に関わらず正しい相手とだけ繋がることが保証される。

    辺レベルの上書きがかかった境界の辺(edge_targets)では、両側の分割数がそろって
    新頂点が入らない。どの辺に何個入るかはケージ辺から決め(_segment_ratio)、
    角の位置はその並びに沿って割り振る。

    diffが1でない、または輪の頂点数がその並びと合わない場合は、旧来の
    最近傍スナップ方式にフォールバックする。
    """
    edge_targets = edge_targets or {}
    diff = high_loop.level - low_loop.level

    # 直前のペアの subdivide_edges で要素が増えているため、輪をindexで引き直す前に
    # 必ずテーブルとindexを取り直す(頂点だけ更新してエッジを忘れて輪の再構築が
    # 壊れたバグが実際にあった。SPEC参照)
    bm_all.verts.ensure_lookup_table()
    bm_all.verts.index_update()
    bm_all.edges.ensure_lookup_table()
    bm_all.edges.index_update()

    if not _loops_are_intact(bm_all, low_loop, high_loop):
        warnings.append(
            rpt_(
                "The boundary between levels {low} and {high} was shifted by an earlier "
                "stitch, so nearest-point snapping was used"
            ).format(low=low_loop.level, high=high_loop.level)
        )
        _stitch_pair_fallback(
            bm_all, low_loop, high_loop, stitched_vert_indices, smooth_rings,
            smooth_falloff, weld_uv,
        )
        return

    closed = low_loop.closed
    ordered_low = _order_loop(low_loop, bm_all)
    ordered_high = _order_loop(high_loop, bm_all)

    if (
        diff != 1
        or high_loop.closed != closed
        or ordered_low is None
        or ordered_high is None
        or len(ordered_low) != len(low_loop.vert_indices)
        or len(ordered_high) != len(high_loop.vert_indices)
        or len(ordered_high) != _expected_high_count(low_loop, high_loop.level, edge_targets)
    ):
        warnings.append(
            rpt_(
                "The level {low} boundary ({low_count} vertices) and the level {high} boundary "
                "({high_count} vertices) cannot be matched in order, so nearest-point snapping "
                "was used"
            ).format(
                low=low_loop.level,
                low_count=len(low_loop.vert_indices),
                high=high_loop.level,
                high_count=len(high_loop.vert_indices),
            )
        )
        _stitch_pair_fallback(
            bm_all, low_loop, high_loop, stitched_vert_indices, smooth_rings,
            smooth_falloff, weld_uv,
        )
        return

    n_low = len(ordered_low)
    n_high = len(ordered_high)

    # 低レベル側の各エッジに対応する高レベル側の区間の数(1 か 2)と、各角までの累計
    cage_by_pair = {}
    for e_idx, cage in zip(low_loop.edge_indices, low_loop.cage_edges):
        a, b = bm_all.edges[e_idx].verts
        cage_by_pair[frozenset((a.index, b.index))] = cage
    gaps = []
    for i in range(n_low if closed else n_low - 1):
        cage = cage_by_pair.get(frozenset((ordered_low[i], ordered_low[(i + 1) % n_low])), -1)
        gaps.append(_segment_ratio(cage, low_loop.level, high_loop.level, edge_targets))
    offsets = [0]
    for gap in gaps[:n_low - 1]:
        offsets.append(offsets[-1] + gap)

    high_cos = [bm_all.verts[i].co.copy() for i in ordered_high]
    tree = kdtree.KDTree(n_high)
    for pos, co in enumerate(high_cos):
        tree.insert(co, pos)
    tree.balance()

    low_cos = [bm_all.verts[i].co.copy() for i in ordered_low]
    low_to_high_pos = []
    for co in low_cos:
        _co, pos, _dist = tree.find(co)
        low_to_high_pos.append(pos)

    if closed:
        # 低レベル側の周回方向と高レベル側の周回方向が一致しているとは限らないため、
        # 対応するhigh位置の進み方(多数決)から方向(+1 or -1)を決める
        forward = backward = 0
        for i in range(n_low):
            a = low_to_high_pos[i]
            b = low_to_high_pos[(i + 1) % n_low]
            d = (b - a) % n_high
            if d == 0:
                continue
            if d <= n_high // 2:
                forward += 1
            else:
                backward += 1
        direction = 1 if forward >= backward else -1
        # 最近傍は角ごとにずれうるので、区間の並びに沿って割り振り直す。起点は多数決
        anchors = Counter(
            (pos - direction * offset) % n_high for pos, offset in zip(low_to_high_pos, offsets)
        )
        anchor = max(sorted(anchors), key=lambda a: anchors[a])
        low_to_high_pos = [(anchor + direction * offset) % n_high for offset in offsets]
    else:
        # 開いた線は端同士が対応し、角は区間の並びどおりに並ぶ
        if (low_cos[0] - high_cos[0]).length > (low_cos[0] - high_cos[-1]).length:
            ordered_high.reverse()
            high_cos.reverse()
        low_to_high_pos = offsets
        direction = 1

    if method == 'DISSOLVE_HIGH':
        _stitch_dissolve_high(
            bm_all, ordered_low, ordered_high, low_to_high_pos, high_cos,
            high_loop, stitched_vert_indices, smooth_rings, smooth_falloff, weld_uv, closed,
        )
        return

    _stitch_subdivide_low(
        bm_all, low_loop, ordered_low, ordered_high, low_cos, low_to_high_pos, high_cos,
        direction, n_low, n_high, high_loop, stitched_vert_indices, smooth_rings,
        smooth_falloff, weld_uv, closed, gaps,
    )


def _stitch_dissolve_high(bm_all, ordered_low, ordered_high, low_to_high_pos, high_cos,
                          high_loop, stitched_vert_indices, smooth_rings, smooth_falloff,
                          weld_uv=True, closed=True):
    """低レベル側は分割せず、高レベル側の中間点を溶解対象にして繋ぐ。

    低レベル側の面は四角のまま残り、境界に沿って高レベル側に三角形が均等に並ぶ。
    従来の「低レベル側を分割してN-gon化し三角面化する」方式だと、境界で一点集中の扇や
    細長い三角形ができていた(ロークさんの用意した理想形と比較して確認)。

    溶解そのものは全ペアの縫合が終わってからまとめて行うため、ここでは一時頂点属性に
    印を付けるだけに留める(index は remove_doubles で振り直されるので使えない)。
    この方式では subdivide_edges を呼ばないぶん、縫合中に要素の並びが変わらない。
    """
    dissolve_layer = bm_all.verts.layers.int.get(_DISSOLVE_LAYER)
    if dissolve_layer is None:
        dissolve_layer = bm_all.verts.layers.int.new(_DISSOLVE_LAYER)

    seed_deltas = {}
    uv_pairs = []
    for i, lo_idx in enumerate(ordered_low):
        v = bm_all.verts[lo_idx]
        target_co = high_cos[low_to_high_pos[i]]
        seed_deltas[v] = target_co - v.co
        v.co = target_co
        uv_pairs.append((v, bm_all.verts[ordered_high[low_to_high_pos[i]]]))

    if weld_uv:
        # 残る境界は低レベル側の点だけなので、その周回順がそのまま境界の並び
        _blend_seam_uvs(bm_all, uv_pairs, closed)
        _weld_seam_uvs(bm_all, uv_pairs)

    # 低レベル側の角に対応しない高レベル側の点(=エッジの中間に増えた点)を溶解する
    corner_positions = set(low_to_high_pos)
    for pos, hi_idx in enumerate(ordered_high):
        if pos not in corner_positions:
            bm_all.verts[hi_idx][dissolve_layer] = 1

    for v in seed_deltas:
        stitched_vert_indices.add(v.index)
    stitched_vert_indices.update(high_loop.vert_indices)

    _blend_correction_inward(seed_deltas, smooth_rings, smooth_falloff, stitched_vert_indices)


def _stitch_subdivide_low(bm_all, low_loop, ordered_low, ordered_high, low_cos,
                          low_to_high_pos, high_cos, direction, n_low, n_high, high_loop,
                          stitched_vert_indices, smooth_rings, smooth_falloff, weld_uv=True,
                          closed=True, gaps=None):
    """低レベル側の境界エッジを分割して高レベル側の点へ合わせる(従来方式)。

    gaps[i] が1のエッジ(両側の分割数がそろっている辺)は分割しない。
    """
    # レイヤーを足すと BMVert の参照が無効になるので、参照を取る前に作っておく
    apex_layer = bm_all.verts.layers.int.get(_SPLIT_APEX_LAYER)
    if apex_layer is None:
        apex_layer = bm_all.verts.layers.int.new(_SPLIT_APEX_LAYER)

    edge_lookup = {}
    for e_idx in low_loop.edge_indices:
        e = bm_all.edges[e_idx]
        v1, v2 = e.verts
        edge_lookup[frozenset((v1.index, v2.index))] = e

    ordered_edges = []
    midpoints = []
    split_index = []
    for i in range(n_low if closed else n_low - 1):
        if gaps is not None and gaps[i] != 2:
            continue
        a_idx, b_idx = ordered_low[i], ordered_low[(i + 1) % n_low]
        ordered_edges.append(edge_lookup[frozenset((a_idx, b_idx))])
        midpoints.append((low_cos[i] + low_cos[(i + 1) % n_low]) * 0.5)
        split_index.append(i)

    new_verts = []
    if ordered_edges:
        op_result = bmesh.ops.subdivide_edges(
            bm_all, edges=ordered_edges, cuts=1, use_grid_fill=False
        )
        new_verts = [v for v in op_result['geom_inner'] if isinstance(v, bmesh.types.BMVert)]

    mid_tree = kdtree.KDTree(len(midpoints))
    for k, co in enumerate(midpoints):
        mid_tree.insert(co, split_index[k])
    mid_tree.balance()

    seed_deltas = {}
    uv_targets = []
    mid_positions = []
    for v in new_verts:
        _co, i, _dist = mid_tree.find(v.co)
        target_pos = (low_to_high_pos[i] + direction) % n_high
        target_co = high_cos[target_pos]
        seed_deltas[v] = target_co - v.co
        v.co = target_co
        uv_targets.append((v, ordered_high[target_pos]))
        mid_positions.append((v, target_pos))

    bm_all.verts.ensure_lookup_table()
    bm_all.verts.index_update()

    uv_pairs = [(v, bm_all.verts[hi_idx]) for v, hi_idx in uv_targets]
    src_by_high_pos = {target_pos: v for v, target_pos in mid_positions}
    for i, lo_idx in enumerate(ordered_low):
        v = bm_all.verts[lo_idx]
        target_co = high_cos[low_to_high_pos[i]]
        seed_deltas[v] = target_co - v.co
        v.co = target_co
        uv_pairs.append((v, bm_all.verts[ordered_high[low_to_high_pos[i]]]))
        src_by_high_pos[low_to_high_pos[i]] = v

    if weld_uv:
        # 残る境界は高レベル側の輪と同じ並び。対応が欠けていたら均さずに溶接だけ行う
        if len(src_by_high_pos) == n_high:
            ring = [(src_by_high_pos[pos], bm_all.verts[ordered_high[pos]]) for pos in range(n_high)]
            _blend_seam_uvs(bm_all, ring, closed)
        _weld_seam_uvs(bm_all, uv_pairs)

    for v in seed_deltas:
        stitched_vert_indices.add(v.index)
    stitched_vert_indices.update(high_loop.vert_indices)

    # subdivide_edges直後、まだ他のbmesh.ops呼び出しを挟んでいないこのタイミングでのみ
    # 新規頂点のBMVert参照が有効なので、ここで即座に内側へ伝播させる
    # (remove_doubles等を挟んでから改めて拾い直すのは参照無効化の罠を踏むため避ける)。
    # stitched_vert_indices には全境界ループの頂点が入っているので、伝播が別の境界へ
    # 届いてそこの位置を崩すことはない
    _blend_correction_inward(seed_deltas, smooth_rings, smooth_falloff, stitched_vert_indices)

    # V字に割るのは溶接の後。3つのレベルが集まる所では分割点が隣の角に重なり、
    # 溶接すると四角に戻る面がある
    for v, hi_idx in uv_targets:
        v[apex_layer] = 1
        bm_all.verts[hi_idx][apex_layer] = 1


def _split_v(face, apex):
    """五角形を apex から向かいの2頂点へ割り、apex を頂点とするV字の三角形3枚にする。

    レベル境界の1:2の継ぎ目にできる五角形は、密な側の真ん中の点を apex にすれば
    形に左右されず同じ割り方になる(BEAUTY は形を見て対角線を選ぶのでそろわない)。
    """
    verts = [loop.vert for loop in face.loops]
    i = verts.index(apex)
    new_face, _loop = bmesh.utils.face_split(face, apex, verts[(i + 2) % 5])
    rest = face if len(face.verts) == 4 else new_face
    bmesh.utils.face_split(rest, apex, verts[(i + 3) % 5])


def _split_marked_pentagons(bm_all):
    """_SPLIT_APEX_LAYER の点をちょうど1つ含む五角形を、その点からV字に割る。"""
    apex_layer = bm_all.verts.layers.int.get(_SPLIT_APEX_LAYER)
    if apex_layer is None:
        return
    for face in [f for f in bm_all.faces if len(f.verts) == 5]:
        apexes = [v for v in face.verts if v[apex_layer] == 1]
        if len(apexes) == 1:
            _split_v(face, apexes[0])


def _dissolve_marked_verts(bm_all, split_v=True):
    """_DISSOLVE_LAYER で印を付けた頂点をまとめて溶解する。

    印は index ではなく頂点属性で持つ。remove_doubles を挟むと index が振り直される
    ためで、中間点は低レベル側のどの点とも重ならないので溶接で消えることもない。
    split_v が真なら、溶解でできる五角形がV字に割れるよう、先に中間点の内側の点から
    境界の両隣の角へ辺を張っておく。
    """
    dissolve_layer = bm_all.verts.layers.int.get(_DISSOLVE_LAYER)
    if dissolve_layer is None:
        return

    bm_all.verts.ensure_lookup_table()
    targets = [v for v in bm_all.verts if v[dissolve_layer] == 1]
    if not targets:
        return
    if split_v:
        for mid in targets:
            seam = [e for e in mid.link_edges if len(e.link_faces) == 1]
            inward = [e for e in mid.link_edges if len(e.link_faces) == 2]
            if len(seam) != 2 or len(inward) != 1:
                continue
            apex = inward[0].other_vert(mid)
            for e in seam:
                face = e.link_faces[0]
                if len(face.verts) > 3 and apex in face.verts:
                    bmesh.utils.face_split(face, e.other_vert(mid), apex)
    bmesh.ops.dissolve_verts(bm_all, verts=targets)


def _order_edge_cycle(edges):
    """エッジ集合を1本の単純な閉曲線として周回順の頂点リストに並べる。できなければNone。"""
    adjacency = defaultdict(list)
    for e in edges:
        a, b = e.verts
        adjacency[a].append(b)
        adjacency[b].append(a)
    if len(adjacency) < 3 or any(len(v) != 2 for v in adjacency.values()):
        return None

    start = min(adjacency, key=lambda v: v.index)
    ordered = [start]
    prev = None
    current = start
    while True:
        a, b = adjacency[current]
        nxt = a if a is not prev else b
        if nxt is start:
            break
        ordered.append(nxt)
        if len(ordered) > len(adjacency):
            return None
        prev, current = current, nxt
    # 複数の輪に分かれていたら途中で閉じる
    if len(ordered) != len(adjacency):
        return None
    return ordered


def _order_edge_path(edges):
    """エッジ集合を1本の閉曲線か両端のある線として並べる。(頂点リスト, 閉じているか) を返す。

    どちらにもならなければ (None, None)。
    """
    adjacency = defaultdict(list)
    for e in edges:
        a, b = e.verts
        adjacency[a].append(b)
        adjacency[b].append(a)
    if all(len(v) == 2 for v in adjacency.values()):
        ordered = _order_edge_cycle(edges)
        return (ordered, True) if ordered is not None else (None, None)

    ends = sorted((v for v, nbrs in adjacency.items() if len(nbrs) == 1), key=lambda v: v.index)
    if len(ends) != 2 or any(len(nbrs) > 2 for nbrs in adjacency.values()):
        return None, None
    ordered = [ends[0]]
    prev = None
    while len(ordered) <= len(adjacency):
        nxt = [v for v in adjacency[ordered[-1]] if v is not prev]
        if not nxt:
            break
        prev = ordered[-1]
        ordered.append(nxt[0])
    if len(ordered) != len(adjacency):
        return None, None
    return ordered, False


def _region_boundary_components(bm):
    """領域のbmeshから、縫合対象の境界を連結成分ごとに (頂点集合, 並べた頂点 or None, 閉じているか) で返す。"""
    seam_layer = bm.edges.layers.int.get(_SEAM_CANDIDATE_LAYER)
    other_layer = bm.edges.layers.int.get(_OTHER_LEVEL_LAYER)
    boundary = {
        e for e in bm.edges
        if len(e.link_faces) == 1 and (seam_layer is None or e[seam_layer] == 1)
    }

    components = []
    visited = set()
    for start in sorted(boundary, key=lambda e: e.index):
        if start in visited:
            continue
        visited.add(start)
        stack = [start]
        edges = []
        while stack:
            edge = stack.pop()
            edges.append(edge)
            for vert in edge.verts:
                for linked in vert.link_edges:
                    if linked not in boundary or linked in visited:
                        continue
                    if other_layer is not None and linked[other_layer] != edge[other_layer]:
                        continue
                    visited.add(linked)
                    stack.append(linked)
        verts = {v for e in edges for v in e.verts}
        ordered, closed = _order_edge_path(edges)
        components.append((verts, ordered, closed))
    return components


def _zip_images(outer, inner, closed=True):
    """外側の輪の各頂点を、1列内側の輪上の対応点(同じ面を共有する最寄りの頂点)へ写す。

    戻り値は (向きを外側に揃えた内側の輪, 各外側頂点の対応index のリスト)。
    対応が周回順にちょうど1周しない場合は ValueError。開いた線(closed=False)では
    端同士が対応し、途中で後戻りしないことを確かめる。
    """
    m = len(inner)
    position = {v: i for i, v in enumerate(inner)}
    images = []
    for a in outer:
        candidates = {w for f in a.link_faces for w in f.verts if w in position}
        if not candidates:
            raise ValueError(rpt_("Some vertices have no match on the inner loop"))
        best = min(candidates, key=lambda w: ((w.co - a.co).length_squared, position[w]))
        images.append(position[best])

    if not closed:
        if images[0] > images[-1]:
            inner = inner[::-1]
            images = [m - 1 - p for p in images]
        if (
            images[0] != 0
            or images[-1] != m - 1
            or any(b < a for a, b in zip(images, images[1:]))
        ):
            raise ValueError(rpt_("The inner line cannot be matched in order from end to end"))
        return inner, images

    forward = backward = 0
    for i in range(len(images)):
        d = (images[(i + 1) % len(images)] - images[i]) % m
        if d == 0:
            continue
        if d <= m // 2:
            forward += 1
        else:
            backward += 1
    if backward > forward:
        inner = [inner[0]] + inner[:0:-1]
        images = [(-p) % m for p in images]

    total = sum((images[(i + 1) % len(images)] - images[i]) % m for i in range(len(images)))
    if total != m:
        raise ValueError(rpt_("The inner loop cannot be matched in order"))
    return inner, images


class _StepPlan:
    __slots__ = (
        "rows", "polygons", "boundary", "kept_boundary", "boundary_starts", "stride", "closed",
    )

    def __init__(self):
        self.closed = True
        self.rows = []
        self.polygons = []
        self.boundary = []
        self.kept_boundary = []
        self.boundary_starts = []
        self.stride = 1


def _plan_step(boundary, closed, low_cos, k, claimed, seam_layer):
    """境界 boundary(レベル差 k の高レベル側)を1段ずつ間引く計画を立てる。

    境界から内側へ k 列の面を剥がし、輪の頂点数が外から 2n, 2n, 4n, ..., 2^k n
    (n は相手の低レベル側の頂点数)になるように間引いて張り直す。各列の張り直しは
    高々 1:2 なので、細分化の段差は1列につき1段に収まる。境界に残す 2n 点は、
    後段の通常の縫合(レベル差1)がそのまま使えるように、1つおきに低レベル側の
    点と重なる位相を選ぶ。両端がメッシュの縁に届く線(closed=False)では、列も
    端から端までの線になり、両端は必ず残す。失敗したら ValueError。
    """
    c = len(boundary)
    stride = 2 ** k
    half = stride // 2

    plan = _StepPlan()
    plan.closed = closed
    plan.boundary = boundary
    plan.stride = half
    if closed:
        n = c // stride
        tree = kdtree.KDTree(len(low_cos))
        for i, co in enumerate(low_cos):
            tree.insert(co, i)
        tree.balance()
        offset = min(
            range(stride),
            key=lambda r: sum(tree.find(boundary[(r + stride * i) % c].co)[2] for i in range(n)),
        )
        plan.boundary_starts = [(offset + half * i) % c for i in range(2 * n)]
    else:
        plan.boundary_starts = list(range(0, c, half))
    plan.kept_boundary = [boundary[i] for i in plan.boundary_starts]

    boundary_set = set(boundary)
    loops = [boundary]
    removed = set()
    for _ in range(k):
        row = []
        for v in loops[-1]:
            for f in v.link_faces:
                if f not in removed:
                    removed.add(f)
                    row.append(f)
        if not row:
            raise ValueError(rpt_("There are no faces to peel inward"))
        if any(f in claimed for f in row):
            raise ValueError(rpt_("Overlaps the stepped stitching of another boundary"))

        inner_edges = []
        seen_edges = set()
        for f in row:
            for e in f.edges:
                if e in seen_edges:
                    continue
                seen_edges.add(e)
                if any(g not in removed for g in e.link_faces):
                    inner_edges.append(e)
        inner, inner_closed = _order_edge_path(inner_edges)
        if inner is None or inner_closed != closed:
            raise ValueError(rpt_(
                "The inner loop is not a single closed loop or line (the region is too narrow)"
            ))

        allowed = set(loops[-1]) | set(inner)
        for f in row:
            for v in f.verts:
                if v not in allowed:
                    raise ValueError(rpt_("The row to peel has an irregular shape"))
                if v in boundary_set:
                    continue
                for e in v.link_edges:
                    if len(e.link_faces) == 2:
                        continue
                    # 開いた線の列はメッシュの縁(元から開いていたエッジ)に接してよい
                    naked = seam_layer is not None and e[seam_layer] == 0
                    if closed or not naked:
                        raise ValueError(rpt_("Reaches another boundary or an open edge"))

        plan.rows.append(row)
        loops.append(inner)

    kept = [plan.kept_boundary]
    maps = []
    for j in range(1, k + 1):
        inner, images = _zip_images(kept[-1], loops[j], closed)
        if j == k:
            kept.append(inner)
            maps.append(images)
            continue

        m = len(inner)
        new = []
        mapping = []
        for i, p in enumerate(images):
            if closed:
                gap = (images[(i + 1) % len(images)] - p) % m
            else:
                gap = images[i + 1] - p if i + 1 < len(images) else 0
            if not new or new[-1] is not inner[p]:
                new.append(inner[p])
            mapping.append(len(new) - 1)
            # 1列目は 1:1 のまま。2列目からは間に1点足して密度を倍にする
            if j >= 2 and gap >= 2:
                new.append(inner[(p + gap // 2) % m])
        if closed and len(new) > 1 and new[-1] is new[0]:
            new.pop()
            mapping = [0 if x == len(new) else x for x in mapping]
        if len(new) < (3 if closed else 2):
            raise ValueError(rpt_("The inner loop is too small"))
        kept.append(new)
        maps.append(mapping)

    for j in range(k):
        outer = kept[j]
        inner = kept[j + 1]
        mapping = maps[j]
        count = len(inner)
        for i in range(len(outer) if closed else len(outer) - 1):
            qi = mapping[i]
            qn = mapping[(i + 1) % len(outer)]
            gap = (qn - qi) % count
            verts = [outer[i], outer[(i + 1) % len(outer)]]
            verts.extend(inner[(qn - t) % count] for t in range(gap + 1))
            plan.polygons.append((j, verts))

    claimed.update(removed)
    return plan


def _apply_step(bm, plan, step_level, split_v=True):
    """_plan_step の計画どおりに面を張り直す。属性は同じ列の元の面から引き継ぐ。

    split_v が真なら、1:2で張り直した五角形を内側の真ん中の点からV字に割る。
    """
    row_sets = [set(row) for row in plan.rows]
    old_faces = [f for row in plan.rows for f in row]
    faces_by_vert = defaultdict(list)
    for f in old_faces:
        for v in f.verts:
            faces_by_vert[v].append(f)
    old_verts = set(faces_by_vert)
    old_edges = {e for f in old_faces for e in f.edges}
    keep_faces = set()

    def best_source(candidates, vert_set):
        return max(candidates, key=lambda f: (len(vert_set & set(f.verts)), -f.index))

    for row_index, verts in plan.polygons:
        vert_set = set(verts)
        existing = bm.faces.get(verts)
        if existing is not None:
            # 元の面と同じ形になった(角で列が縮んだ所など)。そのまま残す
            keep_faces.add(existing)
            continue
        src = best_source(plan.rows[row_index], vert_set)
        # copy_from() はコピー先のPython参照を無効化するため、面の属性は example で渡し、
        # ループは毎回 index で引き直してからコピーする
        face = bm.faces.new(verts, src)
        face.normal_update()
        if face.normal.dot(src.normal) < 0.0:
            face.normal_flip()
        loop_verts = [loop.vert for loop in face.loops]
        for index, vert in enumerate(loop_verts):
            candidates = [f for f in faces_by_vert[vert] if f in row_sets[row_index]]
            origin = best_source(candidates or faces_by_vert[vert], vert_set)
            for old_loop in origin.loops:
                if old_loop.vert is vert:
                    face.loops[index].copy_from(old_loop)
                    break
        if split_v and len(verts) == 5:
            # verts は外側の2点、内側の3点の順。内側の真ん中が密な側の中間点
            _split_v(bm.faces.get(verts), verts[3])

    # 間引いた境界のエッジは、元の境界エッジの属性を引き継いだうえで段付きの印を付ける
    step_layer = bm.edges.layers.int.get(_STEP_LEVEL_LAYER)
    if step_layer is None:
        step_layer = bm.edges.layers.int.new(_STEP_LEVEL_LAYER)
    uv_seam_layer = bm.edges.layers.int.get(_UV_SEAM_LAYER)
    boundary = plan.boundary
    c = len(boundary)
    kept = plan.kept_boundary
    for i, start in enumerate(plan.boundary_starts):
        if not plan.closed and i == len(kept) - 1:
            break
        edge = bm.edges.get((kept[i], kept[(i + 1) % len(kept)]))
        span = [
            bm.edges.get((boundary[(start + t) % c], boundary[(start + t + 1) % c]))
            for t in range(plan.stride)
        ]
        span = [e for e in span if e is not None]
        if edge is None or not span:
            continue
        uv_seam = max(e[uv_seam_layer] for e in span) if uv_seam_layer is not None else 0
        edge.copy_from(span[0])
        edge = bm.edges.get((kept[i], kept[(i + 1) % len(kept)]))
        if uv_seam_layer is not None:
            edge[uv_seam_layer] = uv_seam
        edge[step_layer] = step_level

    for f in old_faces:
        if f not in keep_faces:
            bm.faces.remove(f)
    for v in old_verts:
        if v.is_valid and not v.link_faces:
            bm.verts.remove(v)
    for e in old_edges:
        if e.is_valid and not e.link_faces:
            bm.edges.remove(e)


def _step_down_region(mesh, level, lower_loops, lower_cos, used_lower, face_neighbors,
                      split_v=True):
    """レベル差2以上の相手と接する境界を、細分化後のメッシュの中で1段ずつ間引く。

    mesh(評価済みの高レベル領域)を直接書き換える。対象になるのは、自分より2段以上
    低い既存の境界ループのうち、ケージ上で実際に隣り合っていて、頂点数がちょうど
    1/2^k の輪と組になる境界だけ(頂点数だけで選ぶと、離れた場所の輪とたまたま
    数が合って誤って間引くことがある)。間引いた境界は相手から見て1段上のレベルとして
    扱われ、後段の通常の縫合に回る。間引けなかった場合は _StepFailed を投げる
    (呼び出し側がその面をフォールバックさせる)。
    """
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bm.verts.index_update()
        bm.edges.index_update()
        bm.faces.index_update()
        src_layer = bm.faces.layers.int.get(_SRC_FACE_LAYER)
        seam_layer = bm.edges.layers.int.get(_SEAM_CANDIDATE_LAYER)

        plans = []
        claimed = set()
        for verts, ordered, closed in _region_boundary_components(bm):
            count = len(verts)
            centroid = sum((v.co for v in verts), Vector((0.0, 0.0, 0.0))) / count
            src_faces = set()
            if src_layer is not None:
                src_faces = {f[src_layer] for v in verts for f in v.link_faces}
            neighbor_faces = {j for i in src_faces for j in face_neighbors[i]}
            best = None
            adjacent_gap = None
            for li, low in enumerate(lower_loops):
                if li in used_lower or low.level > level - 2:
                    continue
                if not (neighbor_faces & low.src_faces):
                    continue
                adjacent_gap = low
                k = level - low.level
                if closed != low.closed or _chain_count(len(low.vert_indices), k, low.closed) != count:
                    continue
                distance = (low.centroid - centroid).length
                if best is None or distance < best[0]:
                    best = (distance, li, low, k)
            if best is None:
                if adjacent_gap is not None:
                    # 2段以上低い相手と接しているのに組が作れない。放っておくと穴になる
                    raise _StepFailed(
                        src_faces,
                        rpt_(
                            "Boundary between levels {high} and {low}: vertex counts do not match"
                        ).format(high=level, low=adjacent_gap.level),
                    )
                continue

            _distance, li, low, k = best
            try:
                if ordered is None:
                    raise ValueError(rpt_("The boundary is not a single closed loop or line"))
                plan = _plan_step(ordered, closed, lower_cos[li], k, claimed, seam_layer)
            except ValueError as exc:
                raise _StepFailed(
                    src_faces, rpt_(
                        "Boundary between levels {high} and {low}: {reason}"
                    ).format(high=level, low=low.level, reason=exc)
                ) from exc
            used_lower.add(li)
            plans.append((plan, low.level + 1))

        if not plans:
            return False
        for plan, step_level in plans:
            _apply_step(bm, plan, step_level, split_v)
        bm.to_mesh(mesh)
        return True
    finally:
        bm.free()


def _gap_faces(levels, vertex_faces):
    """レベル差2以上で接している面index の集合を返す。"""
    faces = set()
    for group, _on_open_edge, _non_manifold, _edge_faces in vertex_faces:
        for i in group:
            if any(abs(levels[i] - levels[j]) >= 2 for j in group):
                faces.add(i)
    return faces


def build_adaptive_mesh(context, src_obj, settings, bind_level=None):
    """settingsに基づいてsrc_objから可変細分化メッシュを構築する。BuildResultを返す。

    bind_level を渡すと、追従の設定に関係なくそのレベルのプロキシへ必ずバインドし、
    できなければ RuntimeError にする。
    """
    node_group = settings.node_group
    if node_group is None:
        raise RuntimeError(rpt_("No node group is set"))

    # 入力は「表示用モディファイアより前段までを評価した結果」。前段が無ければ生メッシュ
    upstream_mesh = evaluate_upstream_mesh(context, src_obj)
    src_mesh = upstream_mesh if upstream_mesh is not None else src_obj.data

    # 元オブジェクトに付いている RM_SubdivisionSurface モディファイアをテンプレートとして使う
    template_modifier = None
    for mod in src_obj.modifiers:
        if mod.type == 'NODES' and mod.node_group == node_group:
            template_modifier = mod
            break

    # パネルで設定したノード設定(レベル以外の入力すべて)
    socket_overrides = node_input_overrides(settings)

    requested_levels = _resolve_face_levels(src_mesh, settings.base_level)
    edge_levels = _resolve_edge_levels(src_mesh)

    bm_src = bmesh.new()
    bm_src.from_mesh(src_mesh)
    bm_src.faces.ensure_lookup_table()
    bm_src.faces.index_update()

    result = BuildResult(mesh=None)

    try:
        if (
            upstream_mesh is not None
            and src_obj.data.attributes.get(LEVEL_ATTR_NAME) is not None
            and upstream_mesh.attributes.get(LEVEL_ATTR_NAME) is None
        ):
            result.warnings.append(
                rpt_(
                    "The modifiers above removed the '{name}' attribute, so all faces use the base "
                    "level ({level})"
                ).format(name=LEVEL_ATTR_NAME, level=settings.base_level)
            )

        # 隣接情報はレベル差のクランプと文脈スカートの両方で使う
        face_neighbors = _build_face_neighbors(bm_src)
        vertex_faces = _build_vertex_faces(bm_src)

        # 段付き縫合に失敗した面を基準レベルへ落としてやり直す。落とす面は増える一方なので、
        # 最悪でもレベル差2以上が無くなった時点で終わる。念のため回数にも上限を置く
        forced_faces = set()
        step_failures = []
        for _attempt in range(len(requested_levels) + 2):
            face_levels = requested_levels
            warnings = []
            if settings.stitch_boundary:
                face_levels, fallen = _clamp_level_gaps(
                    requested_levels, vertex_faces, settings.base_level, forced_faces
                )
                if fallen:
                    reason = f" ({step_failures[0]})" if step_failures else ""
                    warnings.append(
                        rpt_(
                            "{count} faces fell back to the base level ({level}) because a level "
                            "difference of 2 or more could not be stitched in steps{reason}"
                        ).format(count=len(fallen), level=settings.base_level, reason=reason)
                    )
            try:
                result.mesh, vert_src_faces = _assemble_adaptive_mesh(
                    context, src_obj, settings, bm_src, face_levels, face_neighbors,
                    node_group, template_modifier, socket_overrides, warnings, edge_levels,
                )
            except _StepFailed as exc:
                step_failures.append(exc.reason)
                new_faces = exc.faces - forced_faces
                if not new_faces:
                    # 失敗箇所の面が特定できない。レベル差2以上の面をまとめて落とす
                    new_faces = _gap_faces(face_levels, vertex_faces) - forced_faces
                    if not new_faces:
                        raise RuntimeError(rpt_(
                            "Stepped stitching failed: {reason}"
                        ).format(reason=exc.reason)) from exc
                forced_faces |= new_faces
                continue
            if bind_level is not None:
                try:
                    bind_to_proxy(
                        context, result.mesh, src_mesh, bind_level, vert_src_faces,
                        node_group, socket_overrides,
                    )
                except RuntimeError:
                    bpy.data.meshes.remove(result.mesh)
                    raise
            elif needs_binding(src_obj, settings):
                try:
                    bind_to_proxy(
                        context, result.mesh, src_mesh, settings.deform_level, vert_src_faces,
                        node_group, socket_overrides,
                    )
                except RuntimeError as exc:
                    warnings.append(rpt_(
                        "Could not set up deformation following: {error}"
                    ).format(error=exc))
            result.warnings.extend(warnings)
            return result
        raise RuntimeError(rpt_(
            "Stepped stitching did not converge: {reason}"
        ).format(reason=step_failures[-1]))
    finally:
        bm_src.free()
        if upstream_mesh is not None:
            bpy.data.meshes.remove(upstream_mesh)


def _assemble_adaptive_mesh(context, src_obj, settings, bm_src, face_levels, face_neighbors,
                            node_group, template_modifier, socket_overrides, warnings,
                            edge_levels=None):
    """レベルの決まった面を領域ごとに細分化して縫い合わせ、結果のMeshを返す。"""
    buffer_rings = settings.transition_buffer_rings if settings.stitch_boundary else 0
    skirt_rings = settings.context_skirt_rings if settings.stitch_boundary else 0

    edge_plan = {}
    if edge_levels is not None:
        edge_plan, edge_warnings = _plan_edge_overrides(bm_src, edge_levels, face_levels)
        warnings.extend(edge_warnings)
    quad_faces = {f.index for f in bm_src.faces if len(f.verts) == 4}
    cage_targets = {e: target for e, (target, _levels) in edge_plan.items()}

    effective_level, buffer_ring = _compute_effective_levels(bm_src, face_levels, buffer_rings)

    faces_by_effective_level = defaultdict(list)
    for poly_index, level in enumerate(effective_level):
        faces_by_effective_level[level].append(poly_index)

    bm_all = bmesh.new()
    all_boundary_loops = []
    used_lower = set()

    try:
        for level, face_indices in sorted(faces_by_effective_level.items()):
            # レベル0は細分化しないので、切り口の評価差を埋める文脈スカートも要らない
            skirt_faces = (
                _compute_skirt_faces(effective_level, face_neighbors, level, skirt_rings)
                if skirt_rings > 0 and level > 0 else set()
            )
            region_face_indices = list(set(face_indices) | skirt_faces) if skirt_faces else face_indices

            region_mesh = _separate_region_mesh(
                bm_src, region_face_indices, f"xxxL0C_MultiLevelSubdiv_Region_L{level}",
                buffer_ring, skirt_faces if skirt_faces else None, effective_level,
            )
            if level > 0:
                try:
                    evaluated_mesh = evaluate_with_node_group(
                        context, region_mesh, node_group, level, template_modifier,
                        socket_overrides,
                    )
                finally:
                    bpy.data.meshes.remove(region_mesh)
            else:
                # レベル0は元メッシュのまま。切り出したものをそのまま使う
                # (後段のfrom_mesh後に他の領域と同じく解放される)
                evaluated_mesh = region_mesh

            if skirt_faces:
                # 評価時にだけ巻き込んだ隣接レベルの面(文脈用スカート)をここで
                # 切り捨てる。切り捨て後もコア領域の形状は、スカートが存在した
                # おかげで本来の(閉じた全体形状での)見え方に近づいている
                trimmed = _trim_skirt(evaluated_mesh)
                if trimmed is not evaluated_mesh:
                    bpy.data.meshes.remove(evaluated_mesh)
                    evaluated_mesh = trimmed

            # 辺レベルの上書き。レベル境界の辺は両側の領域でそれぞれ分割点を減らす
            edge_targets = {
                e: target for e, (target, levels) in edge_plan.items()
                if level in levels and target < level
            }
            if edge_targets:
                try:
                    _collapse_edge_rows(
                        evaluated_mesh, edge_targets, level, quad_faces,
                        settings.triangulate_boundary,
                    )
                except RuntimeError:
                    bpy.data.meshes.remove(evaluated_mesh)
                    raise

            # 2段以上低い相手と接する境界は、bm_all へ入れる前に領域の中で1段ずつ間引く。
            # bm_all 上で面を消すと、後から足す領域の要素が空いた枠に入り並びが崩れるため
            if settings.stitch_boundary and any(l.level <= level - 2 for l in all_boundary_loops):
                bm_all.verts.ensure_lookup_table()
                lower_cos = [
                    [bm_all.verts[i].co.copy() for i in loop.vert_indices]
                    for loop in all_boundary_loops
                ]
                try:
                    _step_down_region(
                        evaluated_mesh, level, all_boundary_loops, lower_cos, used_lower,
                        face_neighbors, settings.triangulate_boundary,
                    )
                except _StepFailed:
                    bpy.data.meshes.remove(evaluated_mesh)
                    raise

            # このレベル領域に遷移帯(格上げされた面)が含まれる場合、同じ面だけを
            # 本来の(格上げ前の)レベルで別途評価し、位置ブレンドの参照先にする
            buffer_face_indices = [
                i for i in face_indices if buffer_ring[i] > 0
            ]
            lowres_reference = None
            if buffer_face_indices:
                original_level = level - 1
                lowres_region_mesh = _separate_region_mesh(
                    bm_src, buffer_face_indices,
                    f"xxxL0C_MultiLevelSubdiv_BufferRef_L{level}",
                )
                if original_level > 0:
                    try:
                        lowres_reference = evaluate_with_node_group(
                            context, lowres_region_mesh, node_group, original_level,
                            template_modifier, socket_overrides,
                        )
                    finally:
                        bpy.data.meshes.remove(lowres_region_mesh)
                else:
                    # 格上げ前がレベル0なら細分化しないものが参照先になる
                    lowres_reference = lowres_region_mesh

            face_start = len(bm_all.faces)
            edge_start = len(bm_all.edges)
            bm_all.from_mesh(evaluated_mesh)
            bpy.data.meshes.remove(evaluated_mesh)

            if lowres_reference is not None:
                _blend_buffer_positions(bm_all, face_start, buffer_rings, lowres_reference)
                bpy.data.meshes.remove(lowres_reference)

            if settings.stitch_boundary:
                all_boundary_loops.extend(
                    _extract_boundary_loops(bm_all, edge_start, level)
                )

        if settings.stitch_boundary and all_boundary_loops:
            pairs, match_warnings = _match_loops(all_boundary_loops, cage_targets)
            warnings.extend(match_warnings)

            # 縫合で位置が確定する頂点は、どのペアの smooth_seam 伝播からも守る必要が
            # あるため、まだ縫合していない輪の頂点も最初から入れておく
            stitched_vert_indices = set()
            for loop in all_boundary_loops:
                stitched_vert_indices.update(loop.vert_indices)
            smooth_rings = settings.smooth_seam_rings if settings.smooth_seam else 0
            # 高いレベルの組から縫う。レベルの違う輪が頂点を共有していると(L0とL2がL1を挟んで
            # 頂点だけで接する等)、その頂点はL1から見て低い側でも高い側でもある。先に上の組で
            # 位置を決めておけば、下の組はそれを高レベル側の位置として読むので食い違わない
            pairs.sort(key=lambda pair: -pair[0].level)
            for low_loop, high_loop in pairs:
                _stitch_pair(
                    bm_all, low_loop, high_loop, stitched_vert_indices,
                    smooth_rings, settings.smooth_seam_factor, warnings,
                    settings.boundary_method, settings.weld_boundary_uv, cage_targets,
                )

            if stitched_vert_indices:
                bm_all.verts.ensure_lookup_table()
                stitched_verts = [bm_all.verts[i] for i in stitched_vert_indices]
                bmesh.ops.remove_doubles(
                    bm_all, verts=stitched_verts, dist=settings.merge_distance
                )

            # 高レベル側の中間点をここでまとめて溶解する。三角面化するときは溶解の前に
            # 辺を張っておき、境界に沿ってV字の三角形が並ぶようにする
            _dissolve_marked_verts(bm_all, settings.triangulate_boundary)

            if settings.triangulate_boundary:
                _split_marked_pentagons(bm_all)
                # remove_doubles後は面のindexが変わり得るため、ここで改めてN-gonを走査する
                # (このパイプラインでN-gonが生じるのは縫合部と段付き縫合の列だけ、という前提)。
                # ここまで残るのは1:2の継ぎ目にならない不規則な面だけ
                ngon_faces = [f for f in bm_all.faces if len(f.verts) > 4]
                if ngon_faces:
                    bmesh.ops.triangulate(
                        bm_all, faces=ngon_faces, quad_method='BEAUTY', ngon_method='BEAUTY'
                    )

        # 面の向きはケージの巻き順をそのまま引き継ぐ。recalc_face_normals で揃え直すと
        # 向きを形から推定し直すため、ケージの法線を裏返しても直しても出力が変わらない
        bm_all.normal_update()

        # 変形のバインドで、出力頂点がどのケージ面から来たかを使う(属性は下で消すので先に読む)
        vert_src_faces = []
        src_face_layer = bm_all.faces.layers.int.get(_SRC_FACE_LAYER)
        bm_all.verts.index_update()
        for vert in bm_all.verts:
            vert_src_faces.append(
                {f[src_face_layer] for f in vert.link_faces} if src_face_layer is not None else set()
            )

        # 縫合対象の判定・遷移帯ブレンドにだけ使う一時属性なので、最終出力には残さない
        for layer_name in (
            _SEAM_CANDIDATE_LAYER, _UV_SEAM_LAYER, _STEP_LEVEL_LAYER, _OTHER_LEVEL_LAYER,
            _SRC_EDGE_LAYER,
        ):
            layer = bm_all.edges.layers.int.get(layer_name)
            if layer is not None:
                bm_all.edges.layers.int.remove(layer)
        for layer_name in (_BUFFER_RING_LAYER, _SKIRT_LAYER, _SRC_FACE_LAYER):
            layer = bm_all.faces.layers.int.get(layer_name)
            if layer is not None:
                bm_all.faces.layers.int.remove(layer)
        for layer_name in (_DISSOLVE_LAYER, _SPLIT_APEX_LAYER):
            layer = bm_all.verts.layers.int.get(layer_name)
            if layer is not None:
                bm_all.verts.layers.int.remove(layer)

        out_mesh = bpy.data.meshes.new(f"{src_obj.name}_MultiLevel_Mesh")
        bm_all.to_mesh(out_mesh)
        out_mesh.update()
        return out_mesh, vert_src_faces
    finally:
        bm_all.free()
