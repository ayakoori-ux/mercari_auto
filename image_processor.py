"""③ 画像補正 ④ 背景除去。

<INPUT_DIR>/<管理ID>/ の元の写真を補正して images/processed/<管理ID>/ に保存する。
INPUT_DIR は .env で指定（例: Googleドライブの同期フォルダ）。空なら images/input。
"""
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance, ImageOps

import config

# 背景除去は rembg と同じ U²-Net モデルを onnxruntime で直接動かす。
# （rembg 本体は numba を読み込み、それが Windows のアプリ制御ポリシーでブロックされるため）
_session = None


def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort

        model = config.BG_MODEL_PATH
        if not model.exists():
            print(f"  背景除去モデルをダウンロード中（初回のみ・約170MB）: {model.name}")
            model.parent.mkdir(parents=True, exist_ok=True)
            tmp = model.with_suffix(".part")
            urllib.request.urlretrieve(config.BG_MODEL_URL, tmp)
            tmp.replace(model)
        _session = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
    return _session


def _remove_background(img: Image.Image) -> Image.Image:
    """背景を透明にした RGBA 画像を返す。"""
    session = _get_session()
    # 前処理: 320x320 に縮小して正規化（rembg の u2net と同じ手順）
    x = np.asarray(img.convert("RGB").resize((320, 320), Image.LANCZOS), dtype=np.float32)
    x = x / max(float(x.max()), 1e-6)
    x = (x - (0.485, 0.456, 0.406)) / (0.229, 0.224, 0.225)
    x = x.transpose(2, 0, 1)[np.newaxis].astype(np.float32)

    pred = session.run(None, {session.get_inputs()[0].name: x})[0][0, 0]
    pred = (pred - pred.min()) / max(float(pred.max() - pred.min()), 1e-6)
    mask = Image.fromarray((pred * 255).astype(np.uint8), "L").resize(img.size, Image.LANCZOS)

    out = img.convert("RGBA")
    out.putalpha(mask)
    return out


def _correct(img: Image.Image) -> Image.Image:
    """③ 明るさ・コントラスト・シャープネスを補正する。"""
    # 明るさ(Y)だけを自動補正して色味は変えない。効きすぎないよう元画像と半々に混ぜる
    y, cb, cr = img.convert("YCbCr").split()
    y = Image.blend(y, ImageOps.autocontrast(y, cutoff=0.5), 0.5)
    img = Image.merge("YCbCr", (y, cb, cr)).convert("RGB")
    img = ImageEnhance.Brightness(img).enhance(config.BRIGHTNESS)
    img = ImageEnhance.Contrast(img).enhance(config.CONTRAST)
    img = ImageEnhance.Sharpness(img).enhance(config.SHARPNESS)
    return img


def _to_square(img: Image.Image) -> Image.Image:
    """余白を足して正方形にし、出力サイズに縮小する。"""
    size = config.OUTPUT_SIZE
    img = img.copy()
    img.thumbnail((size, size), Image.LANCZOS)
    canvas = Image.new("RGB", (size, size), config.BACKGROUND_COLOR)
    offset = ((size - img.width) // 2, (size - img.height) // 2)
    if img.mode == "RGBA":
        canvas.paste(img, offset, mask=img)
    else:
        canvas.paste(img, offset)
    return canvas


def _corner_stats(img: Image.Image) -> tuple[float, float]:
    """四隅（短い辺の BG_CORNER_SIZE 四方）の明るさの平均とばらつき（標準偏差）。"""
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    h, w = gray.shape
    k = max(1, int(min(h, w) * config.BG_CORNER_SIZE))
    corners = np.concatenate([
        gray[:k, :k].ravel(), gray[:k, -k:].ravel(),
        gray[-k:, :k].ravel(), gray[-k:, -k:].ravel(),
    ])
    return float(corners.mean()), float(corners.std())


def _foreground_ratio(cut: Image.Image) -> float:
    """背景除去で残った部分（前景）が画像全体に占める割合。"""
    alpha = np.asarray(cut.getchannel("A"))
    return float((alpha >= config.BG_MASK_THRESHOLD).mean())


def process_image(src: Path, dst: Path, remove_bg: bool = False) -> tuple[Path, str]:
    """1枚の画像を補正（＋背景除去）して保存する。(保存先, 背景除去の結果の説明) を返す。"""
    with Image.open(src) as opened:
        original = ImageOps.exif_transpose(opened).convert("RGB")  # スマホ写真の向きを直す

    img = _correct(original)
    note = "背景除去なし（補正のみ）"
    if remove_bg:
        brightness, spread = _corner_stats(original)
        if brightness >= config.BG_PLAIN_BRIGHTNESS and spread <= config.BG_PLAIN_STD:
            note = f"背景がすでに明るく均一なため背景除去なし（四隅の明るさ{brightness:.0f}・ばらつき{spread:.1f}）"
        else:
            cut = _remove_background(img)
            ratio = _foreground_ratio(cut)
            if config.BG_FOREGROUND_MIN <= ratio < config.BG_FOREGROUND_MAX:
                bbox = cut.getchannel("A").point(lambda a: 255 if a > 20 else 0).getbbox()
                img = cut.crop(bbox) if bbox else cut  # 商品部分だけ切り出して中央に寄せる
                note = f"背景除去しました（前景{ratio:.0%}）"
            else:
                note = f"背景除去を見送りました（前景{ratio:.0%}）"

    out = _to_square(img)
    dst.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst, "JPEG", quality=config.JPEG_QUALITY)
    return dst, note


def list_images(folder: Path) -> list[Path]:
    files = []
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith((".", "~$")):   # 隠しファイル・一時ファイルは無視
            continue
        if p.suffix.lower() not in config.IMAGE_EXTENSIONS:     # .JPEG なども可。desktop.ini や .tmp は無視
            continue
        files.append(p)
    return files[: config.MAX_IMAGES_PER_ITEM]


def find_items() -> list[str]:
    """INPUT_DIR の中にある商品フォルダ（管理ID）の一覧。"""
    folder = config.ensure_input_dir()
    return sorted(p.name for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))


def process_item(item_id: str, remove_bg: bool = config.REMOVE_BACKGROUND) -> list[Path]:
    """1商品分の画像をまとめて処理し、出力先のパス一覧を返す。"""
    src_dir = config.ensure_input_dir() / item_id
    if not src_dir.is_dir():
        raise FileNotFoundError(f"商品フォルダがありません: {src_dir}")
    dst_dir = config.PROCESSED_DIR / item_id
    results = []
    for i, src in enumerate(list_images(src_dir), start=1):
        dst = dst_dir / f"{i:02d}.jpg"
        # 背景除去はファイル名順で1枚目（メイン画像）だけ。2枚目以降は補正と正方形化のみ
        path, note = process_image(src, dst, remove_bg=remove_bg and i == 1)
        print(f"  [{item_id}] {src.name} -> {dst.name}  {note}")
        results.append(path)
    return results


def processed_images(item_id: str) -> list[Path]:
    folder = config.PROCESSED_DIR / item_id
    return list_images(folder) if folder.exists() else []
