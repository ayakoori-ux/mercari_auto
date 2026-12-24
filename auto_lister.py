"""⑦ Playwright でダミー出品画面に自動入力する。

※ 練習用のダミーサイト（dummy_site/index.html）向けです。
  実在のフリマサービスの画面を自動操作するのは、多くの場合その規約で禁止されています。
"""
import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

import config

# シートの列 → 出品画面の選択欄
SELECT_FIELDS = [
    ("#category", "カテゴリ"),
    ("#condition", "商品の状態"),
    ("#shipping-payer", "配送料の負担"),
    ("#shipping-from", "発送元の地域"),
    ("#days-to-ship", "発送までの日数"),
]
# シートの列 → 出品画面の文字入力欄（最大文字数）
TEXT_FIELDS = [("#item-name", "商品名", 40), ("#description", "説明文", 1000)]
# 出品画面のエラー表示（data-for）→ シートの列名
FORM_LABELS = {
    "images": "出品画像", "category": "カテゴリ", "condition": "商品の状態", "name": "商品名",
    "description": "説明文", "shippingPayer": "配送料の負担", "shippingFrom": "発送元の地域",
    "daysToShip": "発送までの日数", "price": "出品価格",
}
PAGE_TIMEOUT_MS = 10_000   # 1つの操作を待つ最大時間（Playwright の初期値30秒は長すぎるため）


class ListingError(Exception):
    """出品できなかった理由（シートの直し方が分かる日本語）の一覧を持つエラー。"""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__(" / ".join(problems))


@dataclass
class ListingResult:
    listing_id: str   # 出品画面が付けた出品ID
    page_path: Path   # 保存した商品ページ（listings/<管理ID>.html）


def save_item_page(page: Page, item_id: str) -> Path:
    """表示中の商品ページを、画像入りの1つのHTMLファイルとして保存する。"""
    html = page.evaluate("""() => {
        const css = [...document.querySelectorAll('style')].map(s => s.textContent).join('\\n');
        const item = document.getElementById('item-page').cloneNode(true);
        item.hidden = false;
        return '<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8">'
             + '<meta name="viewport" content="width=device-width, initial-scale=1">'
             + '<title>' + document.title.replace(/</g, '&lt;') + '</title><style>' + css + '</style></head>'
             + '<body>' + item.outerHTML + '</body></html>';
    }""")
    safe_id = re.sub(r'[\\/:*?"<>|]', "_", str(item_id)) or "item"
    config.LISTINGS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.LISTINGS_DIR / f"{safe_id}.html"
    path.write_text(html, encoding="utf-8")
    return path


class BrowserClosedError(Exception):
    """ブラウザが閉じられた・落ちたため、続けられない。"""


def short_error(e: Exception) -> str:
    """Playwright の長い英語のエラーを1行の日本語にする。"""
    first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    if "Timeout" in first:
        return "時間内に終わりませんでした"
    if "has been closed" in first or "Target closed" in first:
        return "ブラウザが閉じられました"
    return first[:150]


def check_row(page: Page, row: dict, images: list[Path]) -> list[str]:
    """入力する前に、シートの値が出品画面に入れられるかをまとめて確かめる。"""
    problems = []
    if not images:
        item_id = row.get("管理ID", "管理ID")
        problems.append(f"加工済み画像がありません（先に「python main.py process --item {item_id}」を実行してください）")

    for selector, column in SELECT_FIELDS:
        value = str(row.get(column, "")).strip()
        options = page.eval_on_selector_all(
            f"{selector} option", "els => els.filter(e => e.value !== '').map(e => e.textContent.trim())")
        if not value:
            problems.append(f"「{column}」が空です")
        elif value not in options:
            near = difflib.get_close_matches(value, options, n=1, cutoff=0.4)
            hint = f"「{near[0]}」のことですか？" if near else f"選べるのは: {'、'.join(options[:8])}{' など' if len(options) > 8 else ''}"
            problems.append(f"「{column}」の「{value}」は選択肢にありません（{hint}）")

    for _, column, max_len in TEXT_FIELDS:
        value = str(row.get(column, ""))
        if not value.strip():
            problems.append(f"「{column}」が空です")
        elif len(value) > max_len:
            problems.append(f"「{column}」が{len(value)}文字あります（{max_len}文字まで。超えた分が切れてしまうので短くしてください）")
    return problems


def fill_form(page: Page, row: dict, images: list[Path]) -> None:
    """スプレッドシートの1行分の内容をフォームに入力する。失敗したらどの欄かが分かるエラーにする。"""
    steps = [
        ("出品画像", lambda: page.set_input_files("#image-input", [str(p) for p in images])),
        *[(column, lambda s=selector, c=column: page.select_option(s, label=str(row[c]).strip()))
          for selector, column in SELECT_FIELDS],
        *[(column, lambda s=selector, c=column: page.fill(s, str(row[c])))
          for selector, column, _ in TEXT_FIELDS],
        ("出品価格", lambda: page.fill("#price", str(row["出品価格"]))),
    ]
    for column, action in steps:
        try:
            action()
        except PlaywrightError as e:
            if short_error(e) == "ブラウザが閉じられました":
                raise BrowserClosedError("ブラウザが閉じられました") from e
            raise ListingError([f"「{column}」の入力に失敗しました（{short_error(e)}）"]) from e


BROWSER_NAMES = {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}


class AutoLister:
    """ブラウザを1回だけ起動して、複数商品を1つずつ新しいタブで入力する。
    keep_open=True なら、終わってもブラウザを閉じず、人がタブを全部閉じるまで待つ。"""

    def __init__(self, headless: bool = False, slow_mo: int = 150, submit: bool = True,
                 keep_open: bool = config.KEEP_BROWSER_OPEN):
        self.headless = headless
        self.slow_mo = slow_mo
        self.submit = submit
        self.keep_open = keep_open and not headless   # 画面がないときは開いておく意味がない

    def __enter__(self):
        self._pw = sync_playwright().start()
        try:
            self._browser = self._launch()
            # 画面に出すときは、ページの大きさを実際のウィンドウに合わせる。
            # （Playwright の初期値は 1280x720 固定で、画面が小さいと下のほうがはみ出して見えなくなるため）
            self._context = self._browser.new_context(no_viewport=not self.headless)
        except Exception:
            self._pw.stop()
            raise
        return self

    def _launch(self):
        """インストール済みの Chrome / Edge で起動する。失敗したらもう一方で再試行する。"""
        first = config.BROWSER_CHANNEL
        channels = [first] + [c for c in ("chrome", "msedge") if c != first]
        errors = []
        for channel in channels:
            try:
                browser = self._pw.chromium.launch(
                    channel=channel, headless=self.headless, slow_mo=self.slow_mo,
                    args=[] if self.headless else ["--start-maximized"],   # 画面いっぱいに開く
                )
            except Exception as e:
                reason = str(e).strip().splitlines()[0][:150]
                print(f"  ⚠ {BROWSER_NAMES.get(channel, channel)} で起動できませんでした: {reason}")
                errors.append(f"{channel}: {reason}")
                continue
            print(f"  ブラウザ: {BROWSER_NAMES.get(channel, channel)}（バージョン {browser.version}）")
            return browser
        raise RuntimeError("ブラウザを起動できませんでした（" + " / ".join(errors) + "）")

    def __exit__(self, exc_type, *exc):
        # 正常に終わったときだけ、ブラウザを開いたまま人が閉じるのを待つ（Ctrl+C などのときはすぐ閉じる）
        if exc_type is None and self.keep_open:
            self._wait_until_closed()
        try:
            self._browser.close()   # 人がすでに閉じていても、ここでは止めない
        except Exception:
            pass
        self._pw.stop()

    def _wait_until_closed(self) -> None:
        """開いているタブが全部閉じられる（またはブラウザが閉じられる）まで待つ。"""
        try:
            pages = [p for p in self._context.pages if not p.is_closed()]
        except Exception:
            return
        if not pages:
            return
        print(f"\nブラウザは開いたままにしています（タブ {len(pages)} 枚）。"
              "確認が終わったらブラウザを閉じてください。閉じるとこのプログラムも終わります。")
        print("  ※ この黒い画面を先に閉じると、ブラウザもいっしょに閉じます。")
        for page in pages:
            try:
                if not page.is_closed():
                    page.wait_for_event("close", timeout=0)   # 0 = いつまでも待つ
            except Exception:   # ブラウザごと閉じられた
                return

    def _fail(self, page: Page, error: Exception) -> None:
        """出品できなかった商品のタブは閉じる（理由は画面とシートに出すので）。"""
        try:
            page.close()
        except Exception:
            pass
        raise error

    def list_item(self, row: dict, images: list[Path]) -> "ListingResult | None":
        """1商品を新しいタブで入力（と送信）する。送信したら商品ページを保存して ListingResult を返す。
        出品できない理由があれば ListingError を出す。--no-submit のときは入力したタブを残して None。"""
        try:
            page = self._context.new_page()
        except PlaywrightError as e:
            raise BrowserClosedError("ブラウザが閉じられました") from e
        page.set_default_timeout(PAGE_TIMEOUT_MS)
        self._page = page   # 直近のタブ（テストや確認用）

        try:
            page.goto(config.DUMMY_SITE_URL)
            problems = check_row(page, row, images)
        except PlaywrightError as e:
            if short_error(e) == "ブラウザが閉じられました":
                raise BrowserClosedError("ブラウザが閉じられました") from e
            self._fail(page, ListingError([f"出品画面を開けませんでした（{short_error(e)}）"]))
        if problems:
            self._fail(page, ListingError(problems))

        try:
            fill_form(page, row, images)
        except ListingError as e:
            self._fail(page, e)

        if not self.submit:
            print("  入力しました（送信はしていません）。タブは開いたままにします。")
            return None

        try:
            page.click("#submit-button")
            page.wait_for_selector("body[data-submitted='true']", timeout=5000)
        except PlaywrightError as e:
            if short_error(e) == "ブラウザが閉じられました":
                raise BrowserClosedError("ブラウザが閉じられました") from e
            # 出品画面に出たエラーを「どの欄が・なぜ」の形で集める
            shown = page.eval_on_selector_all(
                ".error", "els => els.filter(e => e.textContent.trim()).map(e => [e.dataset.for, e.textContent.trim()])")
            problems = [f"出品画面のエラー: 「{FORM_LABELS.get(key, key)}」{msg}" for key, msg in shown]
            self._fail(page, ListingError(problems or [f"送信後に完了を確認できませんでした（{short_error(e)}）"]))

        listing_id = page.evaluate("document.body.dataset.listingId") or ""
        path = save_item_page(page, row.get("管理ID", listing_id))
        return ListingResult(listing_id, path)   # 商品ページのタブはそのまま開いておく
