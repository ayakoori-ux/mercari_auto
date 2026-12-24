"""スプレッドシートの読み書き。

1行 = 1商品。「ステータス」列で進み具合を管理する:
  画像処理済み → 生成済み / 要確認 →（人が内容と出品価格を確認して）承認済み → 出品済み / エラー
"""
from datetime import datetime

import gspread

import config

# 人が入力する列
INPUT_COLUMNS = ["ブランド", "定価・購入価格", "購入時期", "備考", "出品価格"]

# 列の並び（シートの1行目に入るヘッダー）
COLUMNS = [
    "管理ID", "ステータス",
    # 人が入力（Geminiへの手がかり）
    "ブランド", "定価・購入価格", "購入時期", "備考",
    # Geminiが生成
    "商品名", "説明文", "カテゴリ", "商品の状態",
    # 画像検索の結果
    "参考定価", "参照URL", "一致の自信度",
    "推定ブランド", "参考販売価格", "参考販売価格のURL", "検索候補メモ",
    # Geminiの価格
    "AI参考価格", "価格の根拠", "価格の自信度",
    # 人が決める出品価格
    "出品価格",
    # 配送（初期値あり・変更可）
    "配送料の負担", "発送元の地域", "発送までの日数",
    # 記録
    "出品ID", "出品ページ",
    "画像枚数", "ログ", "更新日時",
]

# 数値として書き込む列
NUMBER_COLUMNS = {"定価・購入価格", "参考定価", "参考販売価格", "AI参考価格", "出品価格", "画像枚数"}

# 以前のバージョンの列名 → 今の列名
RENAMED_COLUMNS = {"価格": "AI参考価格", "自信度": "価格の自信度"}

STATUS_PROCESSED = "画像処理済み"
STATUS_GENERATED = "生成済み"
STATUS_REVIEW = "要確認"
STATUS_APPROVED = "承認済み"
STATUS_LISTED = "出品済み"
STATUS_ERROR = "エラー"

DEFAULTS = {
    "配送料の負担": "送料込み（出品者負担）",
    "発送元の地域": config.DEFAULT_SHIPPING_FROM,
    "発送までの日数": "2~3日で発送",
}


def to_number(value):
    """「¥12,000」「12000円」などを 12000 に。数値にできなければ元の値のまま返す。"""
    text = str(value).strip().replace(",", "").replace("¥", "").replace("￥", "").removesuffix("円")
    return int(text) if text.isdigit() else value


class SheetManager:
    def __init__(self):
        config.require("SPREADSHEET_ID", config.SPREADSHEET_ID)
        if not config.CREDENTIALS_PATH.exists():
            raise SystemExit(f"[設定エラー] {config.CREDENTIALS_PATH} が見つかりません。")
        gc = gspread.service_account(filename=str(config.CREDENTIALS_PATH))
        book = gc.open_by_key(config.SPREADSHEET_ID)
        try:
            self.ws = book.worksheet(config.SHEET_NAME)
        except gspread.WorksheetNotFound:
            self.ws = book.add_worksheet(config.SHEET_NAME, rows=200, cols=len(COLUMNS))
        self._ensure_header()

    # ---- 内部 ----
    def _ensure_header(self):
        values = self.ws.get_all_values()
        header = values[0] if values else []
        if header == COLUMNS:
            return
        # 列の並びが変わった場合は、既存の行を列名で対応づけて並べ直す（データは消さない）
        old_header = [RENAMED_COLUMNS.get(h, h) for h in header]
        rows = []
        for raw in values[1:]:
            if not any(raw):
                continue
            old = dict(zip(old_header, raw))
            rows.append([self._cell(c, old.get(c, "")) for c in COLUMNS])
        if self.ws.col_count < len(COLUMNS):
            self.ws.add_cols(len(COLUMNS) - self.ws.col_count)
        self.ws.clear()
        self.ws.update([COLUMNS, *rows], "A1", value_input_option="RAW")
        self.ws.freeze(rows=1)
        if header:
            print(f"[シート] 列の構成を更新しました（{len(rows)}行を移行）")

    @staticmethod
    def _cell(column: str, value):
        return to_number(value) if column in NUMBER_COLUMNS else value

    def _find_row(self, item_id: str) -> int | None:
        ids = self.ws.col_values(1)
        for i, value in enumerate(ids[1:], start=2):
            if value == item_id:
                return i
        return None

    # ---- 読み込み ----
    def all_rows(self) -> list[dict]:
        return self.ws.get_all_records(expected_headers=COLUMNS, value_render_option="UNFORMATTED_VALUE")

    def rows_by_status(self, status: str) -> list[dict]:
        return [r for r in self.all_rows() if r.get("ステータス") == status]

    def get(self, item_id: str) -> dict | None:
        for r in self.all_rows():
            if str(r.get("管理ID")) == item_id:
                return r
        return None

    # ---- 書き込み ----
    def upsert(self, item_id: str, **fields):
        """管理IDの行があれば更新、なければ追加する。指定しない列はそのまま。
        RAW で書く（"001" のようなIDが数字の 1 に化けないように）。価格などの列だけ数値にする。"""
        fields["更新日時"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        row_no = self._find_row(item_id)
        if row_no is None:
            values = {**DEFAULTS, "管理ID": item_id, **fields}
            self.ws.append_row([self._cell(c, values.get(c, "")) for c in COLUMNS], value_input_option="RAW")
            return
        current = dict(zip(COLUMNS, self.ws.row_values(row_no) + [""] * len(COLUMNS)))
        current.update(fields)
        self.ws.update([[self._cell(c, current.get(c, "")) for c in COLUMNS]], f"A{row_no}",
                       value_input_option="RAW")

    def set_status(self, item_id: str, status: str, log: str = ""):
        self.upsert(item_id, ステータス=status, ログ=log)

    def set_log(self, item_id: str, log: str):
        self.upsert(item_id, ログ=log)
