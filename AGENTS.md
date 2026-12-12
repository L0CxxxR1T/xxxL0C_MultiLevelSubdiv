# AGENTS.md

BlenderのSubdivision SurfaceをGeometry Nodesで再実装したアセット（層1）と、その上に面ごとの可変細分化レベルを載せるPythonアドオン（層2）のリポジトリ。

| パス | 役割 |
| --- | --- |
| `L0CxRM_AdaptiveSubdiv.blend` | 本体。ノードグループと検証用オブジェクト一式 |
| `xxxl0c_scripts/addons/xxxl0c_multi_level_subdiv/` | アドオン本体 |
| `ARCHITECTURE.md` | 層2の各モジュールの詳細と縫合パイプラインの要点 |
| `SPEC_face_level_subdivision.md` | 設計仕様と時系列の作業ログ |
| `L0CxRM_AdaptiveSubdiv.blend1` | Blenderの自動バックアップ。編集対象外 |

## 作業の前後に読み書きするもの

1. 可変レベル機能に手を入れる前に`SPEC_face_level_subdivision.md`を読む。却下した方式と踏んだ罠が日付つきで積んであり、同じ袋小路を再訪しないための記録になっている。今のTODOは「未解決のまま残っている問題」節。
2. アドオンのモジュールに手を入れる前に、`ARCHITECTURE.md`のそのモジュールの節を読む。`core.py`の縫合に触るときは「縫合パイプライン」節も読む。
3. 実装を終えたら、SPECに日付つきの節を追記し、`AGENTS.md`と`ARCHITECTURE.md`の該当箇所を今の挙動どおりに書き換える。

## 開発環境

ビルド・lint・テストの仕組みは無い。検証はBlenderで実行して確かめる。Blender本体はPATHに無いので、フルパスで呼ぶ。

```
C:/Program Files (x86)/Steam/steamapps/common/Blender/blender.exe
```

### 検証の流し方

検証は`--background`の別プロセスで、ケースごとに`timeout`を付けて流す。`--python`に渡すスクリプトはスクラッチに書き捨てる。MCPでロークさんのBlenderに重い処理を流すとメインスレッドで動いてUIが止まり、実際に応答なしになった（生成のたびにシーン全体が再評価される）。MCPは軽い読み取りだけに使う。

### アドオンの有効化

`xxxl0c_scripts`をScript Directory（Preferences > File Paths）に登録し、`[xxxL0C] Multi-level Subdivision`を有効化する。UIはObject Propertiesタブ、モディファイアタブ、View3DのNパネル（カテゴリ`xxxL0C`）の3箇所に同じ内容が出る。

### ノード構成の調査

`.blend`はZstandard圧縮のバイナリでテキストdiffが使えないので、`bpy`からダンプして読む。`bpy.data.node_groups`がノードグラフ、`node_tree.interface.items_tree`がパネルとソケットの構成（`item_type`は`SOCKET`と`PANEL`）。ノードを変えたら前後のダンプを比べる。

## アーキテクチャ

### 層1: Geometry Nodes（細分化エンジン）

- `RM_SubdivisionSurface (4.1+)`は公開インターフェース。入出力は`Geometry`だけで、モディファイアUIにはパネル分けした入力ソケットが並ぶ。
  - Subdivision Level: `Viewport` / `Render` / `Override Simplify Subdivision Limit`
  - Volume Control: `Volume`（メッシュの収縮補正、-1.0〜1.0）
  - Smooth Control: `Subdivision`（単純分割とCatmull-ClarkのMix比）、`UV` / `Boundary`（`GeometryNodeMenuSwitch`でスムーズモードを選ぶ）
  - Crease Control: `Edge Crease` / `Vertex Crease`
  - 内部は`Is Viewport`と複数の`Switch`で実効レベルを決め、フレームでセクションを分けている（"Subdivision Level" / "Subdivide" / "Subdivision Surface" / "Subdivide Subdivision mix" / "Crease Edge・Vertex" / "SS Move Direction"）。
  - "SS Move Direction"（縮み補正）は`NodeGroup`を2回呼ぶ2パス構成で、`Sample Index`で2回の結果を対応付けている。分離や複製は「Frame "Subdivision Surface"とFrame "SS Move Direction"の一式」を単位にする。
- `NodeGroup` / `NodeGroup.001`は内部サブグループ。`Level`（1〜5）を`Compare`で判定し、`Switch`で有効・無効を切り替えながら`Subdivision Surface`ノードを直列に積む。各レベルの`Limit Surface`は無効。
- `L0C_AdaptiveSubdiv`は`RM_SubdivisionSurface (4.1+)`と同じインターフェースの作業用コピー。
- `xxxL0C_MultiLevelSubdiv_Display_<細分化グループ名>`と`xxxL0C_MultiLevelSubdiv_Standard`は、アドオンが毎回作り直す自動生成グループ。変更は`display.py`と`standard_group.py`の組み立てコードで行う。

### 層2: アドオン`xxxl0c_multi_level_subdiv`（可変レベル + 境界縫合）

面属性`subdivision_level`（Face / Int、名前はハードコード）でレベルを指定する。アドオンはレベルごとに領域を切り出して層1で個別に細分化し、レベル境界をbmeshで縫合して1メッシュに戻す。層1のノードグループは無改造で流用する。

レベルの値の意味は次のとおり。

- `0`は「細分化しない」という有効な指定で、GN評価そのものを飛ばす。
- 属性が無い面と負の値の面は基準レベルになる。
- レベル差2以上は段付き縫合で繋ぐ。段付き縫合で扱えない配置の面だけ、警告を出して基準レベルへ落とす（`_clamp_level_gaps`）。

辺属性`subdivision_level_edge`（Edge / Int、`EDGE_LEVEL_ATTR_NAME`）は、その辺に沿った分割数の上書き。`0`は「この辺は分割しない」、負の値は上書きなし。新規レイヤーは0で埋まるので、面と辺のどちらの属性も、作るときは先に全要素を`-1`（指定なし）にする（`operators._ensure_int_layer`がやっている）。

本文中の「ケージ」は生成の入力になるメッシュ（前段のモディファイアを評価した後のもの）を指す。

| モジュール | 役割 |
| --- | --- |
| `properties.py` | 設定`Object.xxxl0c_multi_level_subdiv`と、パネルのノード設定の置き場 |
| `standard_group.py` | 標準の`Subdivision Surface`ノードを包んだグループの生成 |
| `deform_bind.py` | シェイプキーや前段のアーマチュアへの追従 |
| `gn_eval.py` | 一時オブジェクトで層1を評価して確定Meshを返す |
| `core.py` | `build_adaptive_mesh()`。レベル解決から縫合までのパイプライン |
| `apply_shapes.py` | シェイプキーを保持したまま、結果を元のメッシュへ書き込む適用処理 |
| `display.py` | 結果を持つヘルパーオブジェクト、表示用GNモディファイア、編集プレビュー |
| `operators.py` | オペレーターと、生成結果の反映`apply_build_result()` |
| `live_update.py` | 自動更新 |
| `level_overlay.py` | 編集モード中のレベルの色分け表示 |
| `ui.py` | 3箇所のパネルの描画 |
| `translations.py` | UIの日本語訳 |

UIやレポートの文字列はソースに英語で書き、日本語訳を`translations.py`に足す。値を埋め込む文は`rpt_("... {name}").format(name=...)`の形にする（f文字列は訳を引けない）。

一時属性は`core.py`冒頭の`_*_LAYER`定数がすべてで、`_assemble_adaptive_mesh`が`to_mesh`の直前にまとめて削除する。一時属性を足したら、その削除のタプルにも足す。

### モディファイアスタックとの関係

表示用GNモディファイアは普通のモディファイアとしてスタックに並ぶので、前段と後段のどちらのモディファイアも効く（前段は`evaluate_upstream_mesh()`の入力として、後段は表示用モディファイアの出力を受けて）。Pythonではネイティブなモディファイアを登録できないため、実体は「GNモディファイア + どこにもリンクしないヘルパーオブジェクト」で、1オブジェクトに積めるのは1つまで。

公開インターフェース（パネル名・ソケット名・デフォルト値）を変えると、このアセットを使う既存シーンのモディファイア設定が外れる。

## 検証用オブジェクト

| オブジェクト | 正しい状態 |
| --- | --- |
| `Debug_Cube`（Test） | 最小構成の回帰テスト。+X面と-Z面がL1、他4面がL2。非多様体エッジ0本 |
| `Debug_Cube_Prefer`（Test） | ロークさんが手で作った理想の割り（68頂点/82面、三角32/四角50）。`boundary_method='DISSOLVE_HIGH'`の出力と完全一致 |
| `Suzanne_L0CxRM`（Samples） | 実形状での確認。非多様体エッジ0本で、開境界は口の開口部由来だけ（本数はレベル構成で変わる） |
| `Suzanne_RM` / `Suzanne_Std`（Samples） | 比較用の基準（層1の均一レベル / 標準Subsurf） |
| `Suzanne_L0CxRM_LevelNormalize` / `Suzanne_L0CxRM_LevelNormalize_Prefered` | L0の三角形2枚とL2の面がL1を挟んで頂点だけで接する。後者が理想（2734頂点/3020面、開境界68本は口だけ）で、指定レベルを落とさずに縫える |
| `Debug_Grid` / `Debug_Grid_Prefer` | 4x5の開いたグリッドで、行ごとにL0/L3/L1/L2/L0。境界はすべて縁で終わる開いた線。後者が理想（265頂点/352面、三角216/四角136、開境界40本）で、形状とトポロジーが完全一致（上端のL0の列のUVはケージ側が潰れているので一致しない） |
| `Debug_Cylinder` / `Debug_Cylinder_Prefer` | 8角柱（ふたは四角4枚の扇、縁にクリース1.0）を全面L2で。側面の縦の辺を`subdivision_level_edge=0`にした出力が後者（162頂点/160面、すべて四角）と完全一致。一部の辺だけ指定すると、隣の面で段階的に戻る |
| `Suzanne_L0CxRM_test` / `Suzanne_L0CxRM_testPrefered` | 境界UVの確認用（目の周り、`SUBDIVIDE_LOW`）。後者はロークさんが手で直した理想のUVで、頂点と面の並びは生成結果と同じなので、ループUVをindex同士で比べられる |

## 既知の罠

### bpy / bmesh

- Blender 5.xのGNモディファイア入力は`modifier.properties.inputs.Socket_X.value = value`で書く（`modifier["Socket_X"]`は`TypeError: id properties not supported for this type`になる）。この書き込みはdepsgraphの再評価タグを立てないので、書いた後に`obj.update_tag()`を呼ぶ。呼ばないと`view_layer.update()`しても古い結果が返る。
- 編集モード中の`mesh.attributes[...]`は編集内容と同期しておらず、実測では空になる。編集中の属性は`bmesh.from_edit_mesh()`から読む。
- 一時オブジェクトは`hide_select`などで隠す。`Collection.hide_viewport = True`だとdepsgraphがGN評価を飛ばし、未細分化のメッシュが返る。
- `Object.copy()`はカスタムプロパティ（`xxxl0c_multi_level_subdiv`など）ごと複製するので、評価用の一時オブジェクトは複製側で`enabled`を切り、名前（`TEMP_OBJECT_PREFIX`）でもライブ更新の対象から弾く。同じ理由で、Shift+Dや編集モードの分離（P）は複製元と複製先が1つのヘルパーを取り合う。`display.helper_is_foreign()`で検出して切り離す（`live_update._check_for_duplicates`）。
- 所有関係は名前の文字列で記録する。IDプロパティにIDポインタを入れると参照になり、ヘルパーと持ち主が相互参照になって、持ち主を消しても両方残る。
- `bmesh.from_mesh()`で足した要素の`.index`は`ensure_lookup_table()`では更新されないので、`verts.index_update()`と`edges.index_update()`を両方呼ぶ（片方を忘れて輪の再構築が壊れたことがある）。
- `bmesh.ops.*`は直接触っていない要素の参照も無効化しうる（`ReferenceError`）。輪の情報はindexで持ち、使う直前に`ensure_lookup_table()`し直す。
- `copy_from()`（BMVert/BMEdge/BMFace/BMLoop）はコピー先のPython参照を無効化する（5.2で実測）。面は`bm.faces.new(verts, example)`で属性を渡し、ループやエッジはコピー後に`face.loops[i]`や`bm.edges.get()`で引き直す。
- 領域単位の作り替えは、`bm_all`に入れる前の領域メッシュ上で行う。`bm_all`で要素を消すと、後から`from_mesh`で足した要素が空いた枠に入って並びが崩れうる（BMeshのメモリプールは空き枠を再利用する。未実測）。
- `Mesh.copy()`はシェイプキーも複製する。一時オブジェクトで評価すると今の値で変形した形になるので、変形前の形が要るときはキーを消してから評価する。
- `bmesh`の`to_mesh()`は、書き込み先のシェイプキーのデータブロックを残して頂点数だけ合わせる（値・ドライバー・外からの参照は残る。5.2.5で実測）。各キーの形は基準の座標で埋まるので、後から書き込む。
- `bpy.app.handlers`のハンドラには`@bpy.app.handlers.persistent`を付ける。付けないとファイル読み込み時に外れる。`bpy.app.timers`も読み込みで落ちるので、読み込み後に登録し直す。
- `view_layer.update()`は`depsgraph_update_post`ハンドラをその場で同期的に呼ぶ。ハンドラ内で`bpy.app.timers.is_registered()`を見ると実行中のタイマー自身が「登録済み」と答え、そこでの登録要求が黙って捨てられる。

### ノードの組み立て

- `Extrude Mesh`の`Offset`はリンクで繋ぐ。default_valueだけだと未接続扱いで法線方向になり、`Position()`などの文脈依存フィールドを繋いでもゼロ相当になる。動かすなら後段の`Set Position`で。
- `NodeSocketMenu`の選択肢はinterface側に無いので、`GeometryNodeMenuSwitch`の`enum_definition.enum_items`を辿る。新規作成したノードのMenu入力は先頭の項目になるので、interface側の`default_value`を明示的にコピーする。
- 面属性をindex指定で読むときは、`domain`を指定できる`Sample Index`を使う（`Evaluate at Index`はドメインを指定できない）。
- `Corners of Edge`の`Edge Index`は暗黙のコンテキストにならないので、`Index`ノードを明示的に繋ぐ。
