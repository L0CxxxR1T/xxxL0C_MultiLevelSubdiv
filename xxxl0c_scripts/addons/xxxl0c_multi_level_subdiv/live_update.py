"""自動更新(編集モード・ウェイトペイントを抜けたときの再生成)。

設計方針:
- 再生成のきっかけは「編集モードかウェイトペイントを抜けた」と「設定プロパティの変更」だけ。
  depsgraph のジオメトリ更新には反応しない。反応させると、再生成やシグネチャ計算の
  一時オブジェクトが誘発する更新でまた dirty になり、Cycles のレンダープレビューが
  延々と描き直され続ける。
- 編集モードを抜けても、入力メッシュが前回のビルドから変わっていなければ作り直さない。
  判定は座標・トポロジーと、ユーザーが編集できる属性すべてのシグネチャで行う。
- 設定プロパティの変更経由(mark_dirty)は、メッシュが変わらなくても作り直す必要が
  あるため force=True で明示的に強制する。
- 再生成のコストが高いため、ハンドラ内では dirty を積むだけにし、実際の再生成は
  bpy.app.timers で少し遅らせてから(デバウンス)まとめて行う。
- **取りこぼし対策**: ハンドラは @persistent で登録する(でないとファイルを開いた時点で
  外れ、以後自動更新もプレビュー同期も動かなくなる)。加えて、再生成中に呼ばれる
  view_layer.update() はハンドラをその場で再入させるため、その間は suspend_handler()
  で無視する。タイマー実行中に積まれた分は、タイマー自身が最後に拾い直す。
"""

from contextlib import contextmanager

import bpy
import numpy as np
from bpy.app.handlers import persistent
from bpy.app.translations import pgettext_rpt as rpt_

from . import core
from . import display
from .gn_eval import TEMP_OBJECT_PREFIX, evaluate_upstream_mesh
from .operators import apply_build_result
from .properties import sync_node_inputs

_dirty_object_names = set()
_forced_object_names = set()
# 編集モード・ウェイトペイント中の対象。抜けたのを検知した時点で再生成待ちへ回す
_editing_object_names = set()
# 抜けたときに作り直すモード。ウェイトペイントは頂点グループの重みを結果へ反映するため
_WATCHED_MODES = ('EDIT', 'WEIGHT_PAINT')
# 編集モード中に設定が変わって強制再生成を見送った分
_deferred_forced_names = set()
_regen_in_progress = set()
_last_built_signature = {}
# 直近のビルドで出た警告(オブジェクト名 -> 警告リスト)。UIに出すために保持する
_last_warnings = {}

_DEBOUNCE_SECONDS = 0.3

# 自前の評価中に飛んでくる depsgraph 更新を無視するための入れ子カウンタ。
# view_layer.update() は depsgraph_update_post ハンドラをその場で呼ぶため、これが無いと
# 再生成の最中にハンドラが再入し、そこで積まれた dirty がタイマーの外へ取り残される
_handler_depth = 0

# 前回チェックしたときのオブジェクト数。複製の検出を毎回の更新で走らせないための目安
_last_object_count = -1


@contextmanager
def suspend_handler():
    """この中で起きた depsgraph 更新をハンドラに拾わせない。"""
    global _handler_depth
    _handler_depth += 1
    try:
        yield
    finally:
        _handler_depth -= 1


def _enabled_objects():
    for obj in bpy.data.objects:
        # 評価用の一時オブジェクトは設定ごと複製されることがあるため名前でも弾く
        if obj.type != 'MESH' or obj.name.startswith(TEMP_OBJECT_PREFIX):
            continue
        settings = obj.xxxl0c_multi_level_subdiv
        if settings.enabled and settings.live_update:
            yield obj


# 属性の型ごとの (foreach_get のフィールド名, 要素あたりの値の数, numpy の型)
_ATTRIBUTE_LAYOUTS = {
    'FLOAT': ("value", 1, np.float32),
    'INT': ("value", 1, np.int32),
    'INT8': ("value", 1, np.int32),
    'BOOLEAN': ("value", 1, bool),
    'FLOAT_VECTOR': ("vector", 3, np.float32),
    'FLOAT2': ("vector", 2, np.float32),
    'INT32_2D': ("value", 2, np.int32),
    'INT16_2D': ("value", 2, np.int32),
    'FLOAT_COLOR': ("color", 4, np.float32),
    'BYTE_COLOR': ("color", 4, np.float32),
    'QUATERNION': ("value", 4, np.float32),
    'FLOAT4X4': ("value", 16, np.float32),
}

# "." 始まりの内部属性のうち、結果に効くもの(トポロジー)。選択・非表示などは見ない
_SIGNATURE_INTERNAL_ATTRIBUTES = (".edge_verts", ".corner_vert")


def _attribute_hash(attr):
    layout = _ATTRIBUTE_LAYOUTS.get(attr.data_type)
    if layout is None:
        # 文字列など値を読めない型は、有無と個数だけ見る
        return None
    field, width, dtype = layout
    values = np.empty(len(attr.data) * width, dtype=dtype)
    attr.data.foreach_get(field, values)
    return hash(values.tobytes())


def _vertex_group_hash(obj, mesh):
    """頂点グループの名前と重みのハッシュを返す。重みは mesh.attributes に出てこない。"""
    if not obj.vertex_groups:
        return None
    names = tuple(group.name for group in obj.vertex_groups)
    weights = tuple(
        (vert.index, item.group, item.weight) for vert in mesh.vertices for item in vert.groups
    )
    return hash((names, weights))


def _mesh_signature(obj):
    """ビルドの入力メッシュの内容を表す軽量なシグネチャを返す。

    座標・トポロジーに加え、ユーザーが編集できる属性(subdivision_level、シャープ辺・
    フラット面、クリース、UV など)と頂点グループの重みをすべて見る。座標とレベルだけだと、
    Mark Sharp などを変えて編集モードを抜けても「変わっていない」扱いになり、
    結果に反映されなかった。ヘルパー側の差し替えでは入力が変わらないため、
    自分の書き戻しによる再実行をここで止められる。

    見るのは build_adaptive_mesh と同じ「表示用モディファイアより前段までを
    評価した結果」。これで前段のモディファイアの設定変更も検知できる。前段が
    1つも無ければ生メッシュをそのまま見るので、その場合の追加コストは無い。
    """
    with suspend_handler():
        upstream = evaluate_upstream_mesh(bpy.context, obj)
    mesh = upstream if upstream is not None else obj.data
    try:
        parts = [len(mesh.vertices), len(mesh.edges), len(mesh.polygons), len(mesh.loops)]
        for attr in sorted(mesh.attributes, key=lambda a: a.name):
            if attr.name.startswith(".") and attr.name not in _SIGNATURE_INTERNAL_ATTRIBUTES:
                continue
            parts.append((attr.name, attr.domain, attr.data_type, len(attr.data), _attribute_hash(attr)))
        parts.append(_vertex_group_hash(obj, mesh))
        return tuple(parts)
    finally:
        if upstream is not None:
            bpy.data.meshes.remove(upstream)


def mark_dirty(obj, force=True):
    """設定変更のupdateコールバックから呼ばれる。対象を再生成待ちにする。

    force=True の場合、ケージメッシュが変わっていなくても作り直す
    (設定値の変更は形に影響するがメッシュ自体は変わらないため)。
    """
    if obj is None or not isinstance(obj, bpy.types.Object) or obj.type != 'MESH':
        return
    settings = obj.xxxl0c_multi_level_subdiv
    if not settings.enabled or not settings.live_update:
        return
    if obj.name in _regen_in_progress:
        return
    _dirty_object_names.add(obj.name)
    if force:
        _forced_object_names.add(obj.name)
    _schedule_processing()


def note_built(obj, warnings=None):
    """手動生成が終わったことを記録する。

    ライブ更新側のシグネチャを手動生成でも更新しておかないと、書き戻しが誘発した
    depsgraph 更新でそのまま dirty になり、直後にもう一度フル再生成が走ってしまう。
    """
    if obj is None or obj.type != 'MESH':
        return
    _last_warnings[obj.name] = list(warnings) if warnings else []
    try:
        _last_built_signature[obj.name] = _mesh_signature(obj)
    except Exception as exc:
        print(rpt_(
            "[xxxL0C: Multi-level Subdiv] Could not compute the signature of '{name}': {error}"
        ).format(name=obj.name, error=exc))
        _last_built_signature.pop(obj.name, None)


def forget(obj):
    """適用などで対象から外れたオブジェクトの、再生成待ちとビルドの記録を捨てる。"""
    for names in (
        _dirty_object_names, _forced_object_names, _editing_object_names, _deferred_forced_names,
    ):
        names.discard(obj.name)
    _last_built_signature.pop(obj.name, None)
    _last_warnings.pop(obj.name, None)


def last_warnings(obj):
    """直近のビルドで出た警告を返す(UI表示用)。"""
    if obj is None:
        return []
    return _last_warnings.get(obj.name, [])


def _detach_duplicated_helpers():
    """オブジェクト複製で複製元のヘルパーを指してしまった参照を切る。

    Shift+D や編集モードでの分離(P)では、xxxl0c_multi_level_subdiv の設定も表示用
    モディファイアの参照もそのままコピーされるため、複製元と複製先が1つの
    ヘルパーを取り合う。放っておくと、後から生成した方の形が両方の表示に出る。
    """
    for obj in bpy.data.objects:
        if obj.type != 'MESH' or obj.name.startswith(TEMP_OBJECT_PREFIX):
            continue
        settings = obj.xxxl0c_multi_level_subdiv
        if not settings.enabled:
            continue
        if not display.helper_is_foreign(obj, settings.output_object):
            continue

        print(
            rpt_(
                "[xxxL0C: Multi-level Subdiv] '{name}' was using the result of the object it was "
                "duplicated from, so the reference was removed. Generate again to create its "
                "own result"
            ).format(name=obj.name)
        )
        settings.output_object = None
        display.remove_display_modifier(obj)
        _last_built_signature.pop(obj.name, None)
        if settings.live_update:
            mark_dirty(obj)


def _check_for_duplicates():
    """オブジェクト数が変わったときだけ複製の取り違えを調べる。

    depsgraph の更新はマウス操作でも頻繁に飛ぶので、全オブジェクトの走査は
    複製・削除でオブジェクト数が動いたときに限る。
    """
    global _last_object_count
    count = len(bpy.data.objects)
    if count == _last_object_count:
        return
    _last_object_count = count
    _detach_duplicated_helpers()


def _track_edit_mode():
    """編集モード・ウェイトペイントの出入りを見張り、抜けた対象を再生成待ちにする。

    編集プレビューが無効なオブジェクトは display 側の遷移検出に乗らないため、
    ここでは Object.mode を直接見る。メッシュが変わったかどうかは
    _process_dirty_objects のシグネチャ比較で判定する。
    """
    for obj in _enabled_objects():
        if obj.mode in _WATCHED_MODES:
            _editing_object_names.add(obj.name)

    exited = False
    for name in list(_editing_object_names):
        obj = bpy.data.objects.get(name)
        if obj is None:
            _editing_object_names.discard(name)
            _deferred_forced_names.discard(name)
            continue
        if obj.mode in _WATCHED_MODES:
            continue
        _editing_object_names.discard(name)
        _dirty_object_names.add(name)
        if name in _deferred_forced_names:
            _deferred_forced_names.discard(name)
            _forced_object_names.add(name)
        exited = True

    if exited:
        _schedule_processing()


def _sync_edit_previews():
    display.sync_edit_previews()
    # ハンドラ時点ではモードの切り替わりがまだ反映されていないことがあるため、
    # 次のイベントループでもう一度確認する
    _track_edit_mode()
    if _editing_object_names:
        # 編集モードを抜けるのを見張り続ける。depsgraph 更新が来ないまま
        # モードだけ変わったケースでも取りこぼさないようにする
        return _DEBOUNCE_SECONDS
    return None


def _schedule_preview_sync():
    """編集プレビューの同期をタイマーへ回す。

    depsgraph_update_post のハンドラ内から直接モディファイアの入力値を書き換えるのは
    不安定になりやすいため、次のイベントループまで遅らせる。
    """
    if not bpy.app.timers.is_registered(_sync_edit_previews):
        bpy.app.timers.register(_sync_edit_previews, first_interval=0.0)


@persistent
def _on_depsgraph_update(scene, depsgraph):
    if _handler_depth:
        # 自分の再生成・シグネチャ計算が呼んだ view_layer.update() 由来の更新。
        # ここで保留リストやタイマーを触ると、実行中のタイマーと噛み合わずに
        # 再生成待ちだけが取り残される
        return

    # Geometry Nodes 側には編集モードかどうかを判定する手段が無いため、
    # モードの切り替わりをここで拾って表示用モディファイアへ反映する
    # (ライブ更新の有無とは無関係に必要な処理)
    _schedule_preview_sync()

    # 再生成のきっかけは編集モードを抜けたときだけ。ジオメトリ更新そのものには反応しない
    _track_edit_mode()

    # 複製されたオブジェクトが複製元のヘルパーを指したままになっていないか見る
    _check_for_duplicates()

    # 待ちが残っていれば毎回スケジュールする。
    # タイマーが外れたまま dirty だけ残っていると二度と再生成されないため
    if _dirty_object_names:
        _schedule_processing()


def _schedule_processing():
    if not bpy.app.timers.is_registered(_process_dirty_objects):
        bpy.app.timers.register(_process_dirty_objects, first_interval=_DEBOUNCE_SECONDS)


def _process_dirty_objects():
    names = list(_dirty_object_names)
    forced = set(_forced_object_names)
    _dirty_object_names.clear()
    _forced_object_names.clear()
    context = bpy.context

    for name in names:
        obj = bpy.data.objects.get(name)
        if obj is None or name.startswith(TEMP_OBJECT_PREFIX):
            continue
        settings = obj.xxxl0c_multi_level_subdiv
        if not settings.enabled or not settings.live_update or settings.node_group is None:
            continue

        # 編集モード中はケージのメッシュデータが確定していないため、
        # 作り直しは編集モードを抜けてから行う(抜けた時点で _track_edit_mode が拾う)
        if obj.mode == 'EDIT':
            _editing_object_names.add(name)
            if name in forced:
                _deferred_forced_names.add(name)
            continue

        try:
            signature = _mesh_signature(obj)
        except Exception as exc:
            print(rpt_(
                "[xxxL0C: Multi-level Subdiv] Could not compute the signature of '{name}': {error}"
            ).format(name=name, error=exc))
            signature = None

        if (
            name not in forced
            and signature is not None
            and _last_built_signature.get(name) == signature
        ):
            # ケージが前回のビルドから変わっていない。自分の書き戻しによる
            # 再呼び出しがここで止まる(無限ループ防止)
            continue

        _regen_in_progress.add(name)
        try:
            with suspend_handler():
                sync_node_inputs(settings)
                result = core.build_adaptive_mesh(context, obj, settings)
                apply_build_result(context, obj, settings, result)
            _last_warnings[name] = list(result.warnings)
            for warning in result.warnings:
                print(f"[xxxL0C: Multi-level Subdiv] '{name}': {warning}")
            if signature is not None:
                _last_built_signature[name] = signature
        except Exception as exc:
            print(rpt_(
                "[xxxL0C: Multi-level Subdiv] Live update failed for '{name}': {error}"
            ).format(name=name, error=exc))
        finally:
            _regen_in_progress.discard(name)

    if _dirty_object_names:
        # 処理中に積まれた分。ここで拾い直さないとタイマーが外れたまま待ちだけが残る
        # (実行中は _schedule_processing() が登録済み扱いで何もしないため)
        return _DEBOUNCE_SECONDS
    return None


def _sync_all_node_inputs():
    """有効なオブジェクトのノード設定の置き場を、細分化グループの入力に合わせる。

    描画中は書き込めないため、読み込み時・有効化時にまとめて用意しておく
    (無いとパネルに「未読み込み」が並ぶ)。
    """
    for obj in bpy.data.objects:
        if obj.type != 'MESH' or obj.library is not None:
            continue
        settings = obj.xxxl0c_multi_level_subdiv
        if settings.enabled and settings.node_group is not None:
            sync_node_inputs(settings)
    return None


@persistent
def _on_file_load(*args):
    """ファイル読み込み後に内部状態を捨て、読み込んだシーンへ表示を合わせ直す。

    保持しているのは前のファイルのオブジェクト名なので、残すと別ファイルの同名
    オブジェクトを誤って再生成待ちにしてしまう。また、読み込み時点では非 persistent な
    タイマーが全て落ちているため、プレビュー同期をここで登録し直す。
    """
    global _last_object_count
    _dirty_object_names.clear()
    _forced_object_names.clear()
    _editing_object_names.clear()
    _deferred_forced_names.clear()
    _regen_in_progress.clear()
    _last_built_signature.clear()
    _last_warnings.clear()
    _last_object_count = -1
    display.reset_preview_state()
    _schedule_preview_sync()
    _sync_all_node_inputs()


def register():
    if _on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    if _on_file_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_file_load)
    # 登録中は bpy.data を書き換えられないので、次のイベントループで行う
    bpy.app.timers.register(_sync_all_node_inputs, first_interval=0.0)


def unregister():
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
    if _on_file_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_file_load)
    if bpy.app.timers.is_registered(_process_dirty_objects):
        bpy.app.timers.unregister(_process_dirty_objects)
    if bpy.app.timers.is_registered(_sync_edit_previews):
        bpy.app.timers.unregister(_sync_edit_previews)
    if bpy.app.timers.is_registered(_sync_all_node_inputs):
        bpy.app.timers.unregister(_sync_all_node_inputs)
    _dirty_object_names.clear()
    _forced_object_names.clear()
    _editing_object_names.clear()
    _deferred_forced_names.clear()
    _regen_in_progress.clear()
    _last_built_signature.clear()
    _last_warnings.clear()
    global _last_object_count, _handler_depth
    _last_object_count = -1
    _handler_depth = 0
