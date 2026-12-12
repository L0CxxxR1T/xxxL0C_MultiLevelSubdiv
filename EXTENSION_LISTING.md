# Blender Extensions 申請用の原稿

## 入力欄

| 欄 | 内容 |
| --- | --- |
| Name | `[xxxL0C] Multi-level Subdivision`（マニフェストの値） |
| Tagline | `Per-face subdivision levels with stitched boundaries`（マニフェストの値、64文字以内） |
| Tags | Mesh / Modeling / Geometry Nodes（マニフェストの値） |
| Permissions | なし（通信もファイルの読み書きもしない） |
| Support | `https://github.com/L0CxxxR1T/L0CxRM_AdaptiveSubdiv/issues/new`（リポジトリを公開してから有効になる） |

## Description

Markdownで貼り付ける。

```markdown
Multi-level Subdivision lets you choose a subdivision level for each face of a mesh. Keep dense geometry where you need detail, such as around the eyes, and leave the rest light. Where different levels meet, the boundary is stitched, so the result is one connected mesh instead of separate pieces with gaps.

The original mesh is not changed. The result is shown through a Geometry Nodes modifier, so you can keep editing the cage and update the result at any time.

## Quick Start

1. Select a mesh object and open the **xxxL0C** tab in the 3D Viewport sidebar, or the add-on panel in the Object or Modifier properties.
2. Turn on **Enabled** for the object.
3. In Edit Mode, select faces and click a level from 0 to 3 in the sidebar.
4. Return to Object Mode and press **Generate / Update**.

Faces you have not set use the base level. Level 0 leaves a face unsubdivided.

## Features

### Levels per Face and per Edge

- Face levels are stored in a face attribute named `subdivision_level`, so you can also set them with Blender's own attribute tools.
- Edge overrides limit how many times the mesh is divided along selected edges. For example, the side of a cylinder can stay undivided along its length. Neighboring faces return to their normal density step by step.
- In Edit Mode, faces are colored by level and edge overrides are drawn as thick lines.

### Stitched Boundaries

- Choose which side changes to make the connection: simplify the high level side (default), or divide the low level side.
- Neighboring faces can differ by two or more levels.
- UVs are matched along the boundary to avoid texture seams. Existing UV seams are kept.

### Subdivision Settings

- Uses Blender's Subdivision Surface node by default, with UV smoothing, boundary smoothing, limit surface, quality and crease settings in the panel.
- You can use your own Geometry Nodes group instead, if it has an integer input named `Level`, or inputs named `Viewport` and `Render`.

### Shape Keys and Armatures

- The result follows shape keys and the modifiers above it, such as Armature.
- Apply turns the result into a real mesh and keeps shape keys, including their values and drivers. Armature modifiers are kept, and other enabled modifiers above the result are applied with it.

### Auto Update

Optionally regenerate the result when you leave Edit Mode after changing the mesh, or when you change a setting. This is off by default.

## Notes

- The UI is available in English and Japanese.
- Works on mesh objects, with one multi-level subdivision per object.
- While you are in Edit Mode, the preview shows the whole mesh at the base level. The stitched result returns when you leave Edit Mode.
- Auto update does not react to sculpting or to changes in the modifiers above. Press **Generate / Update** after those changes.
- Put Armature modifiers above the add-on's modifier.
- In some layouts, such as three or more levels meeting at one vertex, some faces fall back to the base level and a warning is shown in the panel.
- Stitching adds triangles along level boundaries. On strongly curved areas, some of them can be thin.
- Applying while the armature is posed can slightly change the posed shape.
```

## Release notes（1.0.0）

```markdown
First release
```

## 画像と動画

Icon、Featured image、Previewが1点以上ないと審査に出せない。PreviewはJPEG / PNG / WebP / MP4に対応し、GIFは使えない。1ファイル200MB未満。

UIが写る素材は、Blenderの言語を英語にして撮る。Blenderのロゴは入れない。

### 必須

| ファイル名の案 | 形式 | 内容 |
| --- | --- | --- |
| `L0C_MLS_Icon.png` | PNG 256x256 | 1枚の面の中で粗い格子と細かい格子がつながる図。小さく表示されるので線は太く、文字は入れない |
| `L0C_MLS_0.png` | PNG 1920x1080以上、16:9 | Featured image。左にレベルを色分けしたケージ、右に縫合後のワイヤーフレーム。SNSで共有したときにも使われる |
| `L0C_MLS_1.mp4` | MP4 1920x1080、10〜15秒 | 基本操作。面を選ぶ、レベルを押す、色が付く、編集モードを抜けて生成する、までを1本で見せる |

### あった方がよいもの

| 順 | ファイル名の案 | 内容 | Caption |
| --- | --- | --- | --- |
| 2 | `L0C_MLS_2.png` | 同じモデルの均一レベルと可変レベルを並べたワイヤーフレーム。面数も入れる | Uniform subdivision compared with per-face levels |
| 3 | `L0C_MLS_3.png` | レベル境界の拡大。「高レベル側を間引く」と「低レベル側を分割する」を並べる | Two ways to stitch a level boundary |
| 4 | `L0C_MLS_4.mp4` | シェイプキーのスライダーとアーマチュアを動かし、結果が追従する様子 | The result follows shape keys and armatures |
| 5 | `L0C_MLS_5.mp4` | 円柱の縦の辺に0を指定し、側面の縦方向の分割が消える様子 | Limit subdivision along selected edges |
| 6 | `L0C_MLS_6.mp4` | 適用後もシェイプキーが残り、スライダーが動く様子 | Apply the result and keep shape keys |
| 7 | `L0C_MLS_7.png` | 設定パネルの全体 | Settings panel |

`L0C_MLS_1.mp4`のCaptionは`Set levels on faces, then generate the stitched mesh`にする。

### 撮影に使えるオブジェクト

- 境界の拡大は`Debug_Cube`か`Debug_Grid`、辺の上書きは`Debug_Cylinder`が使える。
- Featured imageと比較画像は`Suzanne_L0CxRM`でも撮れる。顔やキャラクターのモデルなら、細かくしたい場所の違いが伝わりやすい。
- `L0C_MLS_2.png`は、両方とも標準ノードで生成してそろえる。

## 申請前にやること

- [ ] リポジトリを公開する
- [ ] `blender -c extension build`で作ったzipをインストールして、一通り動かす
