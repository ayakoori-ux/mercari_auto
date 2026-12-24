"""フォルダパスや各種設定をまとめたファイル。"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ---- フォルダ ----
# 元画像は「1商品 = 1フォルダ」で置く:  <INPUT_DIR>/<管理ID>/*.jpg
# .env の INPUT_DIR（例: Googleドライブの同期フォルダ）を使う。空なら images/input
INPUT_DIR = Path(os.getenv("INPUT_DIR", "").strip().strip('"')) if os.getenv("INPUT_DIR", "").strip() \
    else BASE_DIR / "images" / "input"
# 補正・背景除去後の画像の出力先:      images/processed/<管理ID>/*.jpg
PROCESSED_DIR = BASE_DIR / "images" / "processed"

# 読み込む写真の拡張子（大文字・小文字は区別しない）。それ以外の desktop.ini や .tmp などは無視する
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_IMAGES_PER_ITEM = 10  # 出品画面に載せられる枚数の上限

# ---- 画像処理 ----
OUTPUT_SIZE = 1080            # 正方形の一辺(px)
REMOVE_BACKGROUND = True      # 背景を除去して白背景にするか（除去するのはファイル名順で1枚目だけ。--no-bg で全画像しない）

# 背景除去の判定
BG_MASK_THRESHOLD = 128       # マスクの値（0〜255）がこれ以上の画素を「前景（残す部分）」とみなす
BG_FOREGROUND_MIN = 0.15      # 前景が画像全体のこの割合未満なら失敗（商品まで消えた）とみなし、除去を見送る
BG_FOREGROUND_MAX = 0.95      # 前景がこの割合以上なら失敗（背景が消えていない）とみなし、除去を見送る
BG_CORNER_SIZE = 0.05         # 背景の判定に使う四隅の大きさ（短い辺に対する割合）
BG_PLAIN_BRIGHTNESS = 230     # 四隅の平均の明るさ（0〜255）がこれ以上で、
BG_PLAIN_STD = 12             # 四隅の明るさのばらつき（標準偏差）がこれ以下なら「明るく均一な背景」として除去しない
BG_MODEL_PATH = BASE_DIR / "models" / "u2net.onnx"
BG_MODEL_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx"
BACKGROUND_COLOR = (255, 255, 255)
BRIGHTNESS = 1.05             # 1.0 = 変更なし
CONTRAST = 1.05
SHARPNESS = 1.2
JPEG_QUALITY = 92

# ---- Gemini ----
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

# ---- 画像検索（参考定価の調査） ----
IMGBB_API_KEY = os.getenv("IMGBB_API_KEY", "")
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
IMGBB_EXPIRATION = 600            # アップロード画像は10分で自動削除
LENS_MAX_CANDIDATES = 5           # Gemini に渡す候補の数
LENS_MONTHLY_LIMIT = 240          # SerpApi 無料枠(月250回)の手前で止める
LENS_USAGE_PATH = BASE_DIR / "logs" / "lens_usage.json"

LENS_BRAND_MIN_COUNT = 3          # 候補（上位5件）のうち何件以上同じなら「推定ブランド」にするか
LENS_QUERY_MAX_CHARS = 100       # 絞り込み語（ブランド＋備考）の最大文字数

# 写真から判断できず、人が埋める箇所の目印（list はこれが残っている行を出品しない）
REQUIRED_MARK = "【要入力】"

# 参考定価・AI参考価格がこの金額以上なら、ステータスを「要確認」にする
REVIEW_PRICE_THRESHOLD = 100_000

# ---- スプレッドシート ----
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
SHEET_NAME = os.getenv("SHEET_NAME", "出品リスト")

# ---- 自動入力 ----
DUMMY_SITE_URL = (BASE_DIR / "dummy_site" / "index.html").as_uri()
DEFAULT_SHIPPING_FROM = "東京都"
# 自動入力に使うブラウザ: "chrome"（Google Chrome）または "msedge"（Microsoft Edge）
# Playwright同梱のChromiumはアプリ制御ポリシーでブロックされるため、インストール済みのブラウザを使う。
# 指定したブラウザで起動できなければ、もう一方で再試行する。
BROWSER_CHANNEL = "chrome"
LISTINGS_DIR = BASE_DIR / "listings"   # 出品した商品のページ（画像入りのHTML）を保存する場所
KEEP_BROWSER_OPEN = True      # list のあと、出品画面（商品ページのタブ）を閉じずに開いておく（--close で閉じる）


def display_path(path: Path) -> str:
    """画面表示用のパス。プロジェクト内ならプロジェクトからの相対パス、
    INPUT_DIR（Googleドライブなどプロジェクト外）の中なら「INPUT_DIR\…」、どちらでもなければフルパス。
    Path.relative_to と違い、どんなパスでもエラーにしない。"""
    path = Path(path)
    for base, label in ((BASE_DIR, ""), (INPUT_DIR, "<INPUT_DIR>")):
        try:
            rel = path.resolve().relative_to(Path(base).resolve())
        except (ValueError, OSError):
            continue
        return str(Path(label) / rel) if label else str(rel)
    return str(path)


def ensure_input_dir() -> Path:
    """元の写真のフォルダがなければ、理由を表示して止める。"""
    if not INPUT_DIR.is_dir():
        raise SystemExit(
            f"[入力フォルダが見つかりません] {INPUT_DIR}\n"
            "Googleドライブが起動しているか確認してください。"
        )
    return INPUT_DIR


def require(name: str, value) -> None:
    """必須の設定が空なら分かりやすいエラーを出す。"""
    if not value:
        raise SystemExit(f"[設定エラー] {name} が設定されていません。.env を確認してください。")
