"""編集モード中の3Dビューに、面の細分化レベルと辺の上書きを色分けして重ねる。

描くのはケージ(編集中のメッシュ)の上で、Blender 標準の編集オーバーレイと同じ位置になる。
編集メッシュの読み直しは重いので、描画用のバッチはオブジェクトごとにキャッシュし、
depsgraph の更新が来たときだけ捨てる(視点操作だけなら作り直さない)。
"""

import blf
import bmesh
import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix
from bpy.app.translations import pgettext_iface as iface_

from .properties import EDGE_LEVEL_ATTR_NAME, LEVEL_ATTR_NAME

# レベル0から順の色。これより高いレベルは最後の色を使う
LEVEL_COLORS = (
    (0.55, 0.55, 0.55),
    (0.20, 0.50, 1.00),
    (0.15, 0.80, 0.35),
    (1.00, 0.85, 0.15),
    (1.00, 0.50, 0.10),
    (0.95, 0.20, 0.20),
    (0.85, 0.30, 0.90),
)
# 属性で指定していない面(基準レベルになる面)は、指定した面と見分けられるよう薄く描く
_FALLBACK_ALPHA_SCALE = 0.4
_EDGE_WIDTH = 3.0
_EDGE_OUTLINE_WIDTH = 6.0
_EDGE_OUTLINE_COLOR = (0.0, 0.0, 0.0, 0.8)
# 視点からの距離に対して手前へ寄せる割合。RMの縮み補正で細分化後の面がケージより
# 外へ膨らむので、ケージの位置のままだとシェーディングに隠れる
_FACE_DEPTH_BIAS = 0.01
_EDGE_DEPTH_BIAS = 0.015

_draw_handles = []
# オブジェクト名 -> _OverlayCache
_caches = {}


def level_color(level):
    return LEVEL_COLORS[max(0, min(level, len(LEVEL_COLORS) - 1))]


class _OverlayCache:
    def __init__(self, base_level, counts):
        self.base_level = base_level
        self.counts = counts
        # (レベル, 基準レベルへのフォールバックか, バッチ)
        self.face_batches = []
        # (上書き値, バッチ)
        self.edge_batches = []


def _mesh_counts(bm):
    return (len(bm.verts), len(bm.edges), len(bm.faces))


def _build_cache(bm, base_level, face_shader, edge_shader):
    cache = _OverlayCache(base_level, _mesh_counts(bm))
    coords = [vert.co[:] for vert in bm.verts]
    bm.verts.index_update()
    bm.faces.index_update()

    face_layer = bm.faces.layers.int.get(LEVEL_ATTR_NAME)
    face_keys = []
    for face in bm.faces:
        value = face[face_layer] if face_layer is not None else -1
        if face.hide:
            face_keys.append(None)
        else:
            face_keys.append((value, False) if value >= 0 else (base_level, True))
    # 三角形ごとの処理が一番重いので、要素の参照はindexだけにする
    face_tris = {}
    for a, b, c in bm.calc_loop_triangles():
        key = face_keys[a.face.index]
        if key is not None:
            face_tris.setdefault(key, []).append((a.vert.index, b.vert.index, c.vert.index))
    for key in sorted(face_tris):
        batch = batch_for_shader(face_shader, 'TRIS', {"pos": coords}, indices=face_tris[key])
        cache.face_batches.append((key[0], key[1], batch))

    edge_layer = bm.edges.layers.int.get(EDGE_LEVEL_ATTR_NAME)
    if edge_layer is not None:
        edge_lines = {}
        for edge in bm.edges:
            value = edge[edge_layer]
            if value < 0 or edge.hide:
                continue
            edge_lines.setdefault(value, []).append((edge.verts[0].index, edge.verts[1].index))
        for value in sorted(edge_lines):
            batch = batch_for_shader(edge_shader, 'LINES', {"pos": coords}, indices=edge_lines[value])
            cache.edge_batches.append((value, batch))
    return cache


def _overlay_objects(context):
    for obj in getattr(context, "objects_in_mode", None) or ():
        if obj.type != 'MESH' or obj.mode != 'EDIT':
            continue
        settings = obj.xxxl0c_multi_level_subdiv
        if settings.enabled and settings.level_overlay and obj.visible_get(viewport=context.space_data):
            yield obj


def _get_cache(obj, face_shader, edge_shader):
    """描画用のキャッシュを返す。編集メッシュが読めなければ None。"""
    try:
        bm = bmesh.from_edit_mesh(obj.data)
    except ValueError:
        return None
    base_level = obj.xxxl0c_multi_level_subdiv.base_level
    cache = _caches.get(obj.name)
    # depsgraph の通知を取りこぼしても、要素数か基準レベルが変われば作り直す
    if cache is None or cache.base_level != base_level or cache.counts != _mesh_counts(bm):
        cache = _build_cache(bm, base_level, face_shader, edge_shader)
        _caches[obj.name] = cache
    return cache


def _biased_projection(projection, region_data, bias):
    """描く位置を視点からの距離の bias 倍だけ手前へ寄せた射影行列を返す。

    透視投影は視点を中心に縮めても画面上の位置が変わらないので、ビュー空間で縮める。
    平行投影はビューの距離を基準に、視線方向へ平行移動する。
    """
    if region_data.is_perspective:
        pull = Matrix.Diagonal((1.0 - bias, 1.0 - bias, 1.0 - bias, 1.0))
    else:
        pull = Matrix.Translation((0.0, 0.0, bias * region_data.view_distance))
    return projection @ pull


def _use_xray(space):
    shading = space.shading
    return shading.show_xray_wireframe if shading.type == 'WIREFRAME' else shading.show_xray


def _draw_view():
    context = bpy.context
    space = context.space_data
    if space is None or space.type != 'VIEW_3D' or not space.overlay.show_overlays:
        return
    objects = list(_overlay_objects(context))
    if not objects:
        return

    face_shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    edge_shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
    projection = gpu.matrix.get_projection_matrix()
    region_data = context.region_data
    viewport_size = gpu.state.viewport_get()[2:]

    previous_depth_test = gpu.state.depth_test_get()
    previous_depth_mask = gpu.state.depth_mask_get()
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_mask_set(False)
    gpu.state.depth_test_set('NONE' if _use_xray(space) else 'LESS_EQUAL')
    try:
        for obj in objects:
            cache = _get_cache(obj, face_shader, edge_shader)
            if cache is None:
                continue
            opacity = obj.xxxl0c_multi_level_subdiv.level_overlay_opacity
            with gpu.matrix.push_pop(), gpu.matrix.push_pop_projection():
                gpu.matrix.multiply_matrix(obj.matrix_world)

                gpu.matrix.load_projection_matrix(_biased_projection(projection, region_data, _FACE_DEPTH_BIAS))
                face_shader.bind()
                for level, fallback, batch in cache.face_batches:
                    alpha = opacity * (_FALLBACK_ALPHA_SCALE if fallback else 1.0)
                    face_shader.uniform_float("color", (*level_color(level), alpha))
                    batch.draw(face_shader)

                if cache.edge_batches:
                    gpu.matrix.load_projection_matrix(_biased_projection(projection, region_data, _EDGE_DEPTH_BIAS))
                    edge_shader.bind()
                    edge_shader.uniform_float("viewportSize", viewport_size)
                    # 面の色と同じ色になっても見分けられるよう、黒い縁取りの上に描く
                    edge_shader.uniform_float("lineWidth", _EDGE_OUTLINE_WIDTH)
                    edge_shader.uniform_float("color", _EDGE_OUTLINE_COLOR)
                    for _value, batch in cache.edge_batches:
                        batch.draw(edge_shader)
                    edge_shader.uniform_float("lineWidth", _EDGE_WIDTH)
                    for value, batch in cache.edge_batches:
                        edge_shader.uniform_float("color", (*level_color(value), 1.0))
                        batch.draw(edge_shader)
    finally:
        gpu.state.blend_set('NONE')
        gpu.state.depth_mask_set(previous_depth_mask)
        gpu.state.depth_test_set(previous_depth_test)

    # 編集モードを抜けたオブジェクトのキャッシュは持ち続けない
    for name in list(_caches):
        obj = bpy.data.objects.get(name)
        if obj is None or obj.mode != 'EDIT':
            del _caches[name]


def _legend_rows(objects):
    face_keys = set()
    edge_values = set()
    for obj in objects:
        cache = _caches.get(obj.name)
        if cache is None:
            continue
        face_keys.update((level, fallback) for level, fallback, _batch in cache.face_batches)
        edge_values.update(value for value, _batch in cache.edge_batches)

    rows = []
    for level, fallback in sorted(face_keys):
        label = f"L{level}"
        if level == 0:
            label += iface_(" (not subdivided)")
        if fallback:
            label += iface_(" (unset faces)")
        rows.append((label, (*level_color(level), _FALLBACK_ALPHA_SCALE if fallback else 1.0)))
    for value in sorted(edge_values):
        rows.append((iface_("Edge Override {level}").format(level=value), (*level_color(value), 1.0)))
    return rows


def _left_offset(context):
    """ツールバーがビューに重なって表示されるときは、その幅だけ右へずらす。"""
    if not context.preferences.system.use_region_overlap:
        return 0
    for region in context.area.regions:
        if region.type == 'TOOLS':
            return region.width
    return 0


def _draw_legend():
    context = bpy.context
    space = context.space_data
    if space is None or space.type != 'VIEW_3D' or not space.overlay.show_overlays:
        return
    rows = _legend_rows(list(_overlay_objects(context)))
    if not rows:
        return

    scale = context.preferences.system.ui_scale
    font_id = 0
    line_height = round(18 * scale)
    swatch = round(10 * scale)
    x = _left_offset(context) + round(16 * scale)
    y = round(16 * scale)

    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    blf.size(font_id, 11 * scale)
    blf.enable(font_id, blf.SHADOW)
    blf.shadow(font_id, 3, 0.0, 0.0, 0.0, 0.8)
    blf.shadow_offset(font_id, 1, -1)
    gpu.state.blend_set('ALPHA')
    try:
        # 下から積むので、見出しが一番上に来るよう逆順に描く
        for label, color in reversed(rows):
            rect = ((x, y), (x + swatch, y), (x + swatch, y + swatch), (x, y + swatch))
            batch = batch_for_shader(shader, 'TRIS', {"pos": rect}, indices=((0, 1, 2), (0, 2, 3)))
            shader.bind()
            shader.uniform_float("color", color)
            batch.draw(shader)
            blf.color(font_id, 1.0, 1.0, 1.0, 1.0)
            blf.position(font_id, x + swatch + round(6 * scale), y, 0)
            blf.draw(font_id, label)
            y += line_height
        blf.position(font_id, x, y, 0)
        blf.draw(font_id, iface_("Subdivision Levels"))
    finally:
        blf.disable(font_id, blf.SHADOW)
        gpu.state.blend_set('NONE')


def tag_redraw(context=None):
    context = context or bpy.context
    for window in getattr(context.window_manager, "windows", ()):
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


@persistent
def _on_depsgraph_update(scene, depsgraph):
    if not _caches:
        return
    updated = set()
    for update in depsgraph.updates:
        datablock = update.id.original
        if isinstance(datablock, bpy.types.Object):
            updated.add(datablock.name)
        elif isinstance(datablock, bpy.types.Mesh):
            updated.update(
                name for name in _caches
                if (obj := bpy.data.objects.get(name)) is not None and obj.data == datablock
            )
    for name in updated:
        _caches.pop(name, None)


@persistent
def _on_file_load(*args):
    _caches.clear()


def register():
    _draw_handles.append(
        bpy.types.SpaceView3D.draw_handler_add(_draw_view, (), 'WINDOW', 'POST_VIEW')
    )
    _draw_handles.append(
        bpy.types.SpaceView3D.draw_handler_add(_draw_legend, (), 'WINDOW', 'POST_PIXEL')
    )
    if _on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    if _on_file_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_file_load)


def unregister():
    for handle in _draw_handles:
        bpy.types.SpaceView3D.draw_handler_remove(handle, 'WINDOW')
    _draw_handles.clear()
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
    if _on_file_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_file_load)
    _caches.clear()
