"""UI の日本語訳。ソースの文字列は英語で書き、ここで ja_JP の訳を登録する。"""

import bpy

# 訳は (コンテキスト, 原文) の完全一致で引かれるので、ソースの英文を直したらここのキーも直す。
# オペレーターの bl_label と layout.operator() の text は "Operator"、それ以外は "*" で引かれる。
# Blender 本体に訳がある原文は、本体の訳が優先される
_JA_DEFAULT = {
    "The mesh was shared with other objects, so it was made single-user before applying":
        "メッシュが他と共有されていたため、複製してから適用しました",
    "Cannot apply because the modifiers above change the mesh structure in the shape key '{name}'. Check settings such as Mirror merge or Weld":
        "シェイプキー '{name}' の形では、前段のモディファイアを通したメッシュの構成が変わるため適用できません（ミラーの結合やウェルドなどの設定を確認してください）",
    "Ignored the level override on {count} edges (they touch non-quad faces, non-manifold geometry or a boundary with a level difference of 2 or more)":
        "辺レベルの上書きを {count} 本の辺で無視しました(四角以外の面、非多様体、レベル差2以上の境界に接しています)",
    "Ignored the level override on {count} edges (a face has overrides in both directions and cannot return to normal step by step)":
        "辺レベルの上書きを {count} 本の辺で無視しました(縦横両方の向きに上書きがかかる面で、段階的に戻せません)",
    "No loop with exactly {expected} vertices matches the level {level} boundary ({count} vertices). Used the loop with the nearest center instead ({used} vertices)":
        "レベル{level}の境界(頂点数{count})に対応する、頂点数{expected}ちょうどの輪が見つかりませんでした。重心が最も近い輪(頂点数{used})で代用しています",
    " and more": " ほか",
    "{count} boundaries have nothing to stitch to ({detail}). They are left open":
        "縫合相手が見つからない境界が{count}個あります({detail})。そこは縫合されずに開いたままになります",
    "The boundary between levels {low} and {high} was shifted by an earlier stitch, so nearest-point snapping was used":
        "レベル{low}とレベル{high}の境界情報が、直前の縫合でずれてしまったため最近傍スナップ方式にフォールバックしました",
    "The level {low} boundary ({low_count} vertices) and the level {high} boundary ({high_count} vertices) cannot be matched in order, so nearest-point snapping was used":
        "レベル{low}の境界(頂点数{low_count})とレベル{high}の境界(頂点数{high_count})が周回順対応付けの前提(頂点数が対応する、輪が単純に閉じている)を満たさないため、最近傍スナップ方式にフォールバックしました",
    "The inner loop cannot be matched in order": "内側の輪との対応が周回順になりません",
    "No node group is set": "ノードグループが設定されていません",
    "Stepped stitching did not converge: {reason}": "段付き縫合のやり直しが収束しませんでした: {reason}",
    "Temporary attributes needed for edge overrides were lost during evaluation":
        "辺レベルの上書きに必要な一時属性が評価後に失われました",
    "level {level} ({count} vertices)": "レベル{level}(頂点数{count})",
    "Some vertices have no match on the inner loop": "内側の輪へ対応が取れない頂点があります",
    "The inner line cannot be matched in order from end to end": "内側の線との対応が端から端まで順に並びません",
    "There are no faces to peel inward": "内側へ剥がせる面がありません",
    "Overlaps the stepped stitching of another boundary": "別の境界の段付き縫合と重なります",
    "The inner loop is not a single closed loop or line (the region is too narrow)":
        "内側の輪が1本の閉曲線/線になりません(領域が細すぎます)",
    "The inner loop is too small": "内側の輪が小さすぎます",
    "The modifiers above removed the '{name}' attribute, so all faces use the base level ({level})":
        "前段のモディファイアを通したところ '{name}' 属性が失われたため、すべての面が基準レベル({level})になります",
    "The length of a dividing line across a face does not match its level":
        "面を横切る分割線の長さが細分化レベルと合いません",
    "Could not order the division points of edge {edge}": "辺 {edge} の分割点を並べられませんでした",
    "A dividing line ended in the middle of a face": "分割線が面の途中で途切れました",
    "Could not determine where a dividing line continues": "分割線の続きが決まりませんでした",
    "The row to peel has an irregular shape": "剥がす列の形が不規則です",
    "Boundary between levels {high} and {low}: vertex counts do not match":
        "レベル{high}とレベル{low}の境界: 頂点数の対応が取れません",
    "The boundary is not a single closed loop or line": "境界が1本の閉曲線/線になりません",
    "Boundary between levels {high} and {low}: {reason}": "レベル{high}とレベル{low}の境界: {reason}",
    "{count} faces fell back to the base level ({level}) because a level difference of 2 or more could not be stitched in steps{reason}":
        "レベル差が2以上で段付き縫合できない箇所があったため、{count}面を基準レベル({level})へフォールバックしました{reason}",
    "Reaches another boundary or an open edge": "別の境界や開いた縁に届きます",
    "Stepped stitching failed: {reason}": "段付き縫合に失敗しました: {reason}",
    "Could not set up deformation following: {error}": "変形への追従を設定できませんでした: {error}",
    "The source face data was lost while evaluating the proxy": "プロキシの評価で元の面の情報が失われました",
    "Could not find a face to bind the deformation to": "変形のバインド先の面が見つかりませんでした",
    "Could not resolve the input sockets of the Switch node": "Switch ノードの入力ソケットを解決できませんでした",
    "[xxxL0C: Multi-level Subdiv] Node group '{name}' does not have Geometry and Level (or Viewport / Render) inputs, so the Edit Mode preview shows only the cage":
        "[xxxL0C: Multi-level Subdiv] ノードグループ '{name}' に Geometry と Level(または Viewport / Render)入力が揃っていないため、編集モードのプレビューはケージ表示にフォールバックします",
    "The display node group '{name}' has no input socket '{socket}'":
        "表示用ノードグループ '{name}' に入力ソケット '{socket}' が見つかりません",
    "[xxxL0C: Multi-level Subdiv] Could not set '{socket}' to '{value}' in the edit preview: {error}":
        "[xxxL0C: Multi-level Subdiv] 編集プレビューの '{socket}' に '{value}' を設定できませんでした: {error}",
    "Node group '{name}' has no level input (Level, or Viewport / Render)":
        "ノードグループ '{name}' にレベルの入力(Level、または Viewport / Render)が見つかりません",
    "Evaluating node group '{name}' at level {level} had no effect (the vertex count is still {count})":
        "ノードグループ '{name}' のレベル{level}評価が反映されませんでした(頂点数が {count} のまま変化していません)",
    "[xxxL0C: Multi-level Subdiv] Node group '{name}' has no input socket '{socket}', so that setting is ignored":
        "[xxxL0C: Multi-level Subdiv] ノードグループ '{name}' に 入力ソケット '{socket}' が無いため、その指定は無視されます",
    "Could not set '{socket}' of node group '{name}' to '{value}': {error}":
        "ノードグループ '{name}' の '{socket}' に '{value}' を設定できませんでした: {error}",
    " (not subdivided)": "（細分化なし）",
    " (unset faces)": "（未指定の面）",
    "Subdivision Levels": "細分化レベル",
    "Edge Override {level}": "辺の上書き {level}",
    "[xxxL0C: Multi-level Subdiv] '{name}' was using the result of the object it was duplicated from, so the reference was removed. Generate again to create its own result":
        "[xxxL0C: Multi-level Subdiv] '{name}' が複製元の生成結果を参照していたため、参照を解除しました(生成し直すと自分の結果が作られます)",
    "[xxxL0C: Multi-level Subdiv] Could not compute the signature of '{name}': {error}":
        "[xxxL0C: Multi-level Subdiv] シグネチャの計算に失敗しました('{name}'): {error}",
    "[xxxL0C: Multi-level Subdiv] Live update failed for '{name}': {error}":
        "[xxxL0C: Multi-level Subdiv] ライブ更新に失敗しました('{name}'): {error}",
    "Generate or update the mesh subdivided with per-face levels":
        "面属性による可変細分化レベルを適用したメッシュを生成、または更新します",
    "Convert the result to a real mesh and keep the shapes, values and drivers of shape keys. Enabled modifiers above are applied as well, except Armature. Multi-level subdivision is turned off on the object afterwards":
        "細分化結果を実際のメッシュに変換し、シェイプキーの形・値・ドライバーを引き継ぎます。これより上にある有効なモディファイアも一緒に適用しますが、アーマチュアは残します。適用後は「有効」がオフになります",
    "Remove the generated result and the modifier that shows it": "生成結果と、それを表示するモディファイアを取り除きます",
    "Create the subdivision_level face attribute. All faces use the base level until you set their levels":
        "subdivision_level 面属性を作成します。レベルを設定するまで、すべての面が基準レベルになります",
    "Write the level to the subdivision_level attribute of the selected faces. 0 keeps the original face":
        "編集モードで選択中の面に subdivision_level 属性を書き込みます（0 は細分化なし、元メッシュのままになります）",
    "Write the level to the subdivision_level_edge attribute of the selected edges to limit subdivision along them. 0 keeps the edge undivided and -1 clears the override. Neighboring faces return to normal step by step":
        "編集モードで選択中の辺に subdivision_level_edge 属性を書き込み、その辺に沿った分割を抑えます（0 はその辺を分割しません。-1 で上書きを解除します）。指定していない隣の面へは、1列ごとに段階的に元の分割へ戻します",
    "Read the inputs of the subdivision node group so that they can be edited in the panel":
        "細分化ノードグループの入力を読み取り、パネルで設定できるようにします",
    "Updated the subdivision result of '{name}'": "'{name}' の細分化結果を更新しました",
    " ({count} shape keys kept)": "（シェイプキー {count} 個を保持）",
    "Applied the subdivision result to '{name}'{suffix}": "'{name}' に細分化結果を適用しました{suffix}",
    "Created the '{name}' attribute": "'{name}' 属性を作成しました",
    "Level": "レベル",
    "Set level {level} on {count} faces": "{count} 面にレベル {level} を設定しました",
    "Cannot apply to linked data": "リンクされたデータには適用できません",
    "Run Generate / Update first": "先に「生成 / 更新」を実行してください",
    "The result belongs to the object this one was duplicated from, so only the reference was removed":
        "複製元の生成結果を参照していたため、参照のみ解除しました",
    "The '{name}' attribute already exists": "'{name}' 属性は作成済みです",
    "Cleared the level override on {count} edges": "{count} 辺のレベル上書きを解除しました",
    "Set level {level} on {count} edges": "{count} 辺にレベル {level} を設定しました",
    "Enabled": "有効",
    "Use multi-level subdivision on this object": "このオブジェクトで可変細分化レベル機能を使用します",
    "Node Group": "ノードグループ",
    "Geometry Nodes group used to subdivide each region": "各領域の細分化本体として使用する Geometry Nodes グループ",
    "Subdivision Engine": "細分化エンジン",
    "Node used to subdivide each region": "各領域の細分化に使うノードを選びます",
    "Base Level": "基準レベル",
    "Level for faces that have no subdivision_level value or a negative one. A value of 0 keeps the original face and does not use the base level":
        "subdivision_level 属性が無い面、または値が負の面に適用するフォールバックレベルです。属性値0は「細分化しない（元メッシュのまま）」という指定として扱われ、この基準レベルにはフォールバックしません",
    "Result Helper": "結果ヘルパー",
    "Internal object that holds the generated result. It is not linked to any collection and is shown through a modifier on the original object. You do not need to change this":
        "生成された細分化結果を保持する内部用オブジェクト。どのコレクションにもリンクされないためアウトライナーや3Dビューには現れず、元オブジェクトに追加されるモディファイア経由で表示されます。手動で変更する必要はありません",
    "Stitch Boundaries": "境界を縫合する",
    "Snap and stitch the boundaries between regions of different levels. When off, the separate results are only joined (for debugging)":
        "レベル差のある領域の境界をスナップして縫合します。オフの場合は分離結果をそのまま結合するだけになります（デバッグ用）",
    "Boundary Method": "境界の割り方",
    "Which side changes its topology to connect a boundary between different levels":
        "レベル差のある境界で、どちら側のトポロジーを変えて繋ぐかを選びます",
    "Triangulate Boundaries": "境界を三角面化する",
    "Triangulate the boundary faces that became n-gons by stitching": "縫合でN-gon化した境界面を三角面化します",
    "Weld Boundary UVs": "境界のUVを結合する",
    "Match the UVs of vertices on level boundaries to the low level side, so that textures have no visible seam there. Existing UV seams are kept":
        "レベル境界で重なる頂点のUVを揃えます。細分化レベルが違うと同じ頂点でもUVの補間量が変わって値がわずかにずれ、頂点が溶接されてもUVだけ割れたまま残ります(テクスチャに継ぎ目が出ます)。低レベル側の値を基準に揃えます。元からUVシームが通っている頂点はそのまま残します",
    "Weld Distance": "溶接距離",
    "Maximum distance for welding boundary vertices": "境界頂点を溶接する際の許容距離",
    "Context Skirt Rings": "文脈スカートの幅（リング数）",
    "Number of rings of neighboring faces to include while a region is subdivided, so that its shape near the boundary matches the whole mesh. The extra faces are removed afterwards. 0 disables this":
        "領域を切り出して単独評価すると、その切り口がGeometry NodesのSubdivision Surfaceにとって本物の開いた境界になり、切り口付近の形状が閉じた全体形状での本来の見え方から目に見えてズレる/折れ曲がることがあります(実測で確認済み)。この設定を有効にすると、評価時にだけ隣接レベルの面を指定リング分だけ一時的に巻き込み(スカート)、評価後にそのスカート部分を切り捨てます。本物の境界がコア領域から離れた場所に来るぶん、コア領域の形状が本来の見え方に近づきます(検証: スカートを使った場合、閉じた全体形状で評価した場合との位置の誤差が0になることを確認済み)。0でこの処理を無効化します",
    "Transition Rings": "遷移帯の幅（リング数）",
    "Experimental. Number of rings on the low level side that blend from the high level shape to the low level shape. Can create non-manifold geometry or degenerate triangles near poles. 0 disables this":
        "レベル境界の低レベル側を、境界から指定リング分だけ一時的に高レベルへ格上げして評価し、その位置を元のレベルへ向けて徐々にブレンドします。急激な解像度差を遷移帯全体になだらかに分散させることで、境界の縫合三角形が極端に細長くなる（スリバー三角形）のを緩和する狙いですが、境界に極(pole)が近いと頂点数の対応がズレて逆に非多様体や退化三角形を生むことが確認されています。実験的機能のため既定では0（無効）",
    "Smooth Seam Offsets": "境界のズレを内側へ馴染ませる",
    "Spread the position correction made at the boundary over several rings inward to soften visible steps":
        "境界は位置を合わせて溶接しているだけで、面の向き(曲率)はレベルごとに独立しているため段差が目立つことがあります。境界で生じた位置補正量を、内側へ数リング分だけ減衰させながら伝播させることで段差を馴染ませます(反復平均ではない一方向の拡散なので、三角面化した部分でも波打ちません)",
    "Seam Rings": "伝播させるリング数",
    "Number of rings on the low level side that receive the position correction":
        "境界の位置補正量を、低レベル側の内側へ何リング分まで伝播させるか",
    "Falloff": "減衰率",
    "Factor applied to the correction at each ring. Smaller values fade out sooner":
        "1リング進むごとに補正量へ掛ける係数。小さいほど早く減衰し、影響範囲が狭くなります",
    "Edit Mode Preview": "編集モードでプレビュー",
    "In Edit Mode, show the whole cage subdivided at the base level instead of the generated result, which is not updated while editing. When off, only the cage is shown":
        "編集モード中は、生成済みの可変レベル結果の代わりに、ケージ全体を基準レベルで細分化したプレビューを表示します。編集中は可変レベルの再生成を行わない（抜けてからまとめて行う）ため、古い結果が残るのを避ける目的です。表示は Geometry Nodes が直接行うので、編集操作への追従は自動更新より軽快です。オフにすると編集モードではケージだけが見えます",
    "Level Colors": "レベルを色分け表示",
    "In Edit Mode, color faces by level and draw edge overrides as thick lines. Faces without a level of their own are drawn fainter. Hidden together with the viewport overlays":
        "編集モード中、面を細分化レベルごとの色で塗り、辺の上書きを太線で表示します。属性で指定していない面(基準レベルになる面)は薄く表示されます。3Dビューのオーバーレイを切ると一緒に消えます",
    "Opacity": "不透明度",
    "Opacity of the level colors": "レベルの色分け表示の不透明度",
    "Follow Deformation": "変形に追従",
    "Make the result follow shape keys and the modifiers above it, such as Armature, on every frame. This makes playback slightly slower. Has no effect on objects without shape keys or modifiers above":
        "シェイプキーや前段のモディファイア(アーマチュアなど)による変形に、生成結果を毎フレーム追従させます。ケージを「変形の精度」のレベルで一律に細分化したプロキシを毎フレーム作るぶん、再生が少し重くなります。シェイプキーも前段のモディファイアも無いオブジェクトでは何もしません",
    "Deform Accuracy": "変形の精度",
    "Subdivision level of the proxy used to read the deformation. Higher values follow bends more accurately but play back slower":
        "変形を読み取るプロキシの細分化レベルです。高いほど曲げたときの形が正確になり、再生は重くなります",
    "Auto Update": "自動更新",
    "Regenerate when you leave Edit Mode after changing the mesh, or when you change a setting. Sculpting and changes to the modifiers above are not detected, so use Generate / Update after those":
        "編集モードを抜けたときにメッシュが変更されていれば、自動で再生成します。上記の設定を変更したときも再生成します。スカルプトモードなど編集モード以外での変更や前段のモディファイアの変更では再生成しないため、その場合は「生成 / 更新」を実行してください",
    "(No options)": "（選択肢がありません）",
    "Subdivide with the specified Geometry Nodes group": "指定した Geometry Nodes グループで細分化します",
    "Built-in Node": "標準ノード",
    "Subdivide with Blender's Subdivision Surface node. A wrapper node group is created automatically":
        "Blender 標準の Subdivision Surface ノードで細分化します（ラッパーのノードグループを自動で作成して使います）",
    "Simplify High Side": "高レベル側を間引く",
    "Dissolve the extra boundary points on the high level side and keep the low level faces as quads. Triangles line up evenly along the boundary, so thin triangles are less likely":
        "高レベル側の境界にできる中間点を溶解し、低レベル側の面は四角のまま残します。境界に沿って三角形が均等に並ぶため、細長い三角形が出にくくなります",
    "Divide Low Side": "低レベル側を分割する",
    "Divide the boundary edges on the low level side to match the points on the high level side. Low level faces become n-gons, and triangulating them can create thin triangles or fans":
        "低レベル側の境界エッジを分割して高レベル側の点に合わせます（従来方式）。低レベル側の面がN-gonになり、三角面化で細長い三角形や一点集中の扇ができることがあります",
    "A node tree named '{name}' exists but is not a Geometry Nodes tree":
        "'{name}' という名前の Geometry Nodes 以外のノードツリーがあります",
    "Could not create the input for the Menu Switch item '{name}'":
        "Menu Switch に項目 '{name}' の入力ができませんでした",
    "'{socket}' of the Subdivision Surface node has no option '{name}' (the options may have changed in this version of Blender): {error}":
        "標準の Subdivision Surface ノードの '{socket}' に '{name}' がありません(Blender のバージョンで選択肢が変わった可能性があります): {error}",
    "Node Settings": "ノード設定",
    "Stitching": "縫合設定",
    "Display": "表示",
    "Shown at base level {level} while editing": "編集中は基準レベル {level} で表示されます",
    "Live Update": "ライブ更新",
    "Attribute: {name}": "属性: {name}",
    "Level attribute not created": "属性が未作成です",
    "Edge Overrides: {name}": "辺の上書き: {name}",
    "Input: result of {count} modifiers above": "入力: 前段のモディファイア {count} 個を通した結果",
    "Result: {count} faces": "結果: {count} 面",
    "Result: not generated": "結果: 未生成です",
    "Not available in Edit Mode": "編集モード中は生成できません",
    "Warnings in the last build: {count}": "前回のビルドで警告 {count} 件",
    "{name} (this type cannot be edited in the panel)": "{name}（パネルから設定できない型です）",
    "{name} (not loaded)": "{name}（未読み込み）",
    "...and more": "…ほか",
    "Place Armature modifiers above this modifier": "アーマチュアはこのモディファイアより上に置いてください",
    "Set level on selected faces:": "選択中の面にレベルを設定:",
    "0 keeps the original face": "0 は細分化なし（元メッシュのまま）です",
    "Limit subdivision along selected edges:": "選択中の辺に沿った分割を抑える:",
    "Neighbors blend back gradually": "隣の面へは段階的に元の分割へ戻ります",
    "Enable to show levels as colors": "有効にするとレベルが色分け表示されます",
}

_JA_OPERATOR = {
    "Generate / Update": "生成 / 更新",
    "Apply (Keep Shape Keys)": "適用（シェイプキーを保持）",
    "Clear Result": "結果を削除",
    "Create Attribute": "属性を作成",
    "Set Level on Selected Faces": "選択面にレベルを設定",
    "Set Level on Selected Edges": "選択辺にレベルを設定",
    "Load Node Settings": "ノード設定を読み込む",
    "Clear": "解除",
}

translations_dict = {
    "ja_JP": {
        **{("*", msgid): text for msgid, text in _JA_DEFAULT.items()},
        **{("Operator", msgid): text for msgid, text in _JA_OPERATOR.items()},
    },
}


def register():
    bpy.app.translations.register(__package__, translations_dict)


def unregister():
    bpy.app.translations.unregister(__package__)
