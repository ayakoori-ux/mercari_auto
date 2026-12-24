"""全体の実行。モードを選んで動かす。

使い方:
  python main.py                      # メニューから選ぶ
  python main.py process              # ③④ 画像補正・背景除去
  python main.py generate             # ⑤ 画像検索で参考定価を調べ、Geminiで出品内容とAI参考価格を作る
  python main.py list                 # ⑦「承認済み」で「出品価格」が入った商品をダミー画面に自動入力
  python main.py show --item 001      # 出品した商品のページを開く（--item なしで一覧）
  python main.py all                  # process → generate まで（出品は人の確認後に list で）

オプション:
  --item 001        特定の管理IDだけ処理する（複数回指定可）
  --no-bg           背景除去をしない
  --headless        ブラウザを表示しない
  --no-submit       入力だけして「出品する」は押さない（目で確認する）
  --no-sheet        スプレッドシートを使わず結果を画面に表示するだけ（process / generate）
  --brand ナイキ     ブランド（--no-sheet のとき。シートを使うときは「ブランド」列）
  --note "..."      補足情報（--no-sheet のとき。シートを使うときは「備考」列）
  --close           list が終わったらブラウザを閉じる（初期設定では開いたまま）
  --open            list で出品したあと、商品ページをふだんのブラウザで開く
  --no-lens         画像検索（参考定価の調査）をしない
  --lens-processed  画像検索に元画像ではなく加工後（背景除去後）の画像を使う
"""
import argparse
import sys
from pathlib import Path

import config
import image_processor
import sheet_manager as sm


def _sheet(use_sheet: bool):
    return sm.SheetManager() if use_sheet else None


def _target_items(args) -> list[str]:
    items = args.item or image_processor.find_items()
    if not items:
        print(f"商品フォルダがありません。{config.INPUT_DIR}\\<管理ID>\\ に写真を入れてください。")
    return items


def review_reasons(brand: str, ai_price: int, ref_price: int | None = None,
                   price_confidence: str = "", match_confidence: str = "",
                   est_brand: str = "") -> list[str]:
    """人の確認が必要な理由の一覧（空なら確認不要）。"""
    reasons = []
    if str(brand).strip():
        reasons.append("ブランド品")
    elif est_brand:
        reasons.append(f"推定ブランド{est_brand}を人が確認してください")
    if not ref_price:
        reasons.append("参考定価が空欄")
    if price_confidence == "低":
        reasons.append("価格の自信度が低")
    if match_confidence == "低":
        reasons.append("一致の自信度が低")
    if ref_price and ref_price >= config.REVIEW_PRICE_THRESHOLD:
        reasons.append(f"参考定価が{config.REVIEW_PRICE_THRESHOLD:,}円以上")
    if ai_price >= config.REVIEW_PRICE_THRESHOLD:
        reasons.append(f"AI参考価格が{config.REVIEW_PRICE_THRESHOLD:,}円以上")
    return reasons


def listing_price(row: dict) -> tuple[int | None, str]:
    """「出品価格」列を検査する。(価格, スキップ理由) を返す。"""
    value = sm.to_number(row.get("出品価格", ""))
    if value == "" or value is None:
        return None, "出品価格が空のためスキップしました（AI参考価格を見て入力してください）"
    if not isinstance(value, int):
        return None, f"出品価格「{value}」が数字ではないためスキップしました"
    if not 300 <= value <= 9_999_999:
        return None, f"出品価格 {value:,}円 が範囲外（300〜9,999,999円）のためスキップしました"
    return value, ""


def unfilled_reason(row: dict) -> str:
    """説明文に【要入力】が残っていればスキップ理由を返す。"""
    count = str(row.get("説明文", "")).count(config.REQUIRED_MARK)
    if count:
        return f"説明文に{config.REQUIRED_MARK}が{count}か所残っているためスキップしました（シートで埋めてください）"
    return ""


def lens_image(item_id: str, use_processed: bool, processed: list):
    """画像検索に使う画像。基本は元画像の1枚目（背景除去すると検索精度が落ちるため）。"""
    if not use_processed:
        folder = config.ensure_input_dir() / item_id
        originals = image_processor.list_images(folder) if folder.exists() else []
        if originals:
            return originals[0]
        print("  ⚠ 元画像が見つからないため、加工後の画像で画像検索します")
    return processed[0]


def _print_research(r) -> None:
    if r.candidates:
        print("  画像検索の候補:")
        for c in r.candidates:
            print(f"    {c.no}) {c.title} / {c.price} / {c.source}")
            print(f"       {c.link}")
            if c.verdict:
                print(f"       → {c.verdict}")
    if r.error:
        print(f"  ⚠ 画像検索: {r.error}（処理は続けます）")
    if r.judgement:
        print(f"  判断: {r.judgement}")
    if r.candidates or r.judgement:
        price = f"¥{r.reference_price:,}" if r.reference_price else "（判断できず空欄）"
        print(f"  参考定価: {price} / 一致の自信度: {r.match_confidence or '-'}")
        print(f"  参照URL: {r.reference_url or '（なし）'}")
    if r.resale_price:
        print(f"  参考販売価格（定価ではありません）: ¥{r.resale_price:,}")
        print(f"    {r.resale_url}")
    if r.estimated_brand:
        print(f"  推定ブランド: {r.estimated_brand}（上位{len(r.candidates)}件中{r.estimated_brand_count}件・未確認）")


def _research_fields(r) -> dict:
    return {
        "参考定価": r.reference_price or "",
        "参照URL": r.reference_url,
        "一致の自信度": r.match_confidence,
        "推定ブランド": r.estimated_brand,
        "参考販売価格": r.resale_price or "",
        "参考販売価格のURL": r.resale_url,
        "検索候補メモ": r.memo(),
    }


def run_process(args):
    sheet = _sheet(not args.no_sheet)
    for item_id in _target_items(args):
        print(f"▶ 画像処理: {item_id}")
        try:
            paths = image_processor.process_item(item_id, remove_bg=not args.no_bg)
            if sheet:
                row = sheet.get(item_id)
                # すでに生成・承認・出品が進んでいる行のステータスは戻さない
                if row is None or row.get("ステータス") in ("", sm.STATUS_ERROR, sm.STATUS_PROCESSED):
                    sheet.upsert(item_id, ステータス=sm.STATUS_PROCESSED, 画像枚数=len(paths), ログ="")
                else:
                    sheet.upsert(item_id, 画像枚数=len(paths))
        except Exception as e:
            print(f"  ✖ 失敗: {e}")
            if sheet:
                sheet.set_status(item_id, sm.STATUS_ERROR, f"画像処理: {e}")


def run_generate(args):
    import content_generator

    sheet = _sheet(not args.no_sheet)
    if args.item:
        items = args.item
    elif sheet:
        items = [str(r["管理ID"]) for r in sheet.rows_by_status(sm.STATUS_PROCESSED)]
    else:
        items = image_processor.find_items()

    for item_id in items:
        print(f"▶ 出品内容を生成: {item_id}")
        images = image_processor.processed_images(item_id)
        if not images:
            print("  ✖ 加工済み画像がありません（先に process を実行）")
            continue
        try:
            # 人が入力した手がかり（シートの列 / --no-sheet のときは引数）
            row = (sheet.get(item_id) if sheet else None) or {}
            info = {
                "brand": args.brand if args.brand is not None else row.get("ブランド", ""),
                "list_price": row.get("定価・購入価格", ""),
                "purchased": row.get("購入時期", ""),
                "note": args.note if args.note is not None else row.get("備考", ""),
            }

            # 画像検索で参考定価を調べる（失敗しても止めない）
            research = None
            if not args.no_lens:
                import price_research
                image = lens_image(item_id, args.lens_processed, images)
                print(f"  画像検索に使う画像: {config.display_path(image)}")
                research = price_research.research(image, str(info["brand"]), str(info["note"]))
                _print_research(research)

            listing = content_generator.generate_listing(
                images, **info,
                ref_price=research.reference_price if research else None,
                ref_url=research.reference_url if research else "",
                est_brand=research.estimated_brand if research else "",
            )

            ref_price = research.reference_price if research else None
            reasons = review_reasons(info["brand"], listing.price, ref_price,
                                     listing.confidence.value,
                                     research.match_confidence if research else "",
                                     research.estimated_brand if research else "")
            status = sm.STATUS_REVIEW if reasons else sm.STATUS_GENERATED
            log = f"要確認: {'、'.join(reasons)}" if reasons else ""

            print(f"  商品名: {listing.title}")
            print(f"  カテゴリ: {listing.category.value} / 状態: {listing.condition.value}")
            print(f"  AI参考価格: ¥{listing.price:,}（価格の自信度: {listing.confidence.value}）")
            print(f"  価格の根拠: {listing.price_reason}")
            print(f"  ステータス: {status}" + (f"（{'、'.join(reasons)}）" if reasons else ""))
            if sheet:
                sheet.upsert(
                    item_id,
                    ステータス=status,
                    商品名=listing.title,
                    説明文=listing.description,
                    カテゴリ=listing.category.value,
                    商品の状態=listing.condition.value,
                    AI参考価格=listing.price,
                    価格の根拠=listing.price_reason,
                    価格の自信度=listing.confidence.value,
                    ログ=log,
                    **(_research_fields(research) if research else {}),
                )
            else:
                print("  説明文:\n" + "\n".join("    " + l for l in listing.description.splitlines()))
        except Exception as e:
            print(f"  ✖ 失敗: {e}")
            if sheet:
                sheet.set_status(item_id, sm.STATUS_ERROR, f"生成: {e}")

    if sheet:
        print(f"\nシートで内容を確認・修正し、「出品価格」を入力してから"
              f"ステータスを「{sm.STATUS_APPROVED}」にしてください。")


def run_list(args):
    from auto_lister import AutoLister, BrowserClosedError, ListingError

    sheet = _sheet(True)
    rows = sheet.rows_by_status(sm.STATUS_APPROVED)
    if args.item:
        rows = [r for r in rows if str(r["管理ID"]) in args.item]

    done, skipped, failed = [], [], []
    ready = []
    for row in rows:
        item_id = str(row["管理ID"])
        price, reason = listing_price(row)
        reason = reason or unfilled_reason(row)
        if reason:
            print(f"▷ スキップ: {item_id} … {reason}")
            sheet.set_log(item_id, reason)
            skipped.append(item_id)
        else:
            ready.append({**row, "出品価格": price})

    if not ready:
        print(f"出品できる商品がありません（ステータス「{sm.STATUS_APPROVED}」で、出品価格が入力済みかつ"
              f"{config.REQUIRED_MARK}が残っていないもの）。")
        _print_list_summary(done, skipped, failed, [], args.no_submit)
        return

    not_run, pages = [], []
    with AutoLister(headless=args.headless, submit=not args.no_submit,
                    keep_open=config.KEEP_BROWSER_OPEN and not args.close) as lister:
        for n, row in enumerate(ready):
            item_id = str(row["管理ID"])
            print(f"▶ 自動入力: {item_id} {row.get('商品名', '')}（¥{row['出品価格']:,}）")
            try:
                result = lister.list_item(row, image_processor.processed_images(item_id))
            except ListingError as e:
                _report_failure(sheet, item_id, e.problems)
                failed.append(item_id)
                continue
            except BrowserClosedError:
                print("  ✖ ブラウザが閉じられたため、ここで止めます。")
                not_run = [str(r["管理ID"]) for r in ready[n:]]
                break
            except Exception as e:  # 想定していないエラー。種類と1行目だけ残す
                first = (str(e).strip().splitlines() or [""])[0][:150]
                _report_failure(sheet, item_id, [f"想定外のエラー（{type(e).__name__}）: {first}"])
                failed.append(item_id)
                continue
            if result is None:
                print("  ✔ 入力完了（未送信）")
            else:
                sheet.upsert(item_id, ステータス=sm.STATUS_LISTED, 出品ID=result.listing_id,
                             出品ページ=str(result.page_path), ログ="")
                print(f"  ✔ 出品完了（出品ID {result.listing_id}）")
                print(f"     商品ページ: {config.display_path(result.page_path)}")
                pages.append(result.page_path)
            done.append(item_id)

        # 結果はブラウザを開いたまま待つ前に出す
        _print_list_summary(done, skipped, failed, not_run, args.no_submit)
        if pages:
            print(f"\n出品した商品のページは「python main.py show --item 管理ID」でいつでも開けます。")
            if args.open:
                _open_pages(pages)


def _open_pages(paths) -> None:
    """保存した商品ページを、ふだん使っているブラウザで開く。"""
    import webbrowser
    for path in paths:
        webbrowser.open(Path(path).resolve().as_uri())


def run_show(args):
    """出品した商品のページ（listings/<管理ID>.html）を開く。--item がなければ一覧を出す。"""
    saved = sorted(config.LISTINGS_DIR.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if config.LISTINGS_DIR.exists() else []
    if not args.item:
        if not saved:
            print("出品した商品のページはまだありません（list で出品すると保存されます）。")
            return
        print("出品した商品のページ（新しい順）:")
        for p in saved:
            print(f"  {p.stem}")
        print("開くには: python main.py show --item 管理ID")
        return
    found = []
    for item_id in args.item:
        path = config.LISTINGS_DIR / f"{item_id}.html"
        if path.exists():
            found.append(path)
            print(f"▶ 開きます: {item_id}（{config.display_path(path)}）")
        else:
            print(f"✖ {item_id} の商品ページはありません（まだ出品していないか、--no-submit で入力だけした商品です）")
    _open_pages(found)


def _report_failure(sheet, item_id: str, problems: list[str]) -> None:
    """失敗の理由を箇条書きで表示し、シートのログに直し方つきで書く。"""
    print(f"  ✖ 出品できませんでした（{len(problems)}件の問題）")
    for p in problems:
        print(f"     ・{p}")
    print(f"     → シートを直してから、ステータスを「{sm.STATUS_APPROVED}」に戻してください")
    log = "出品できません: " + " / ".join(problems) + f"（直したらステータスを「{sm.STATUS_APPROVED}」に戻す）"
    sheet.set_status(item_id, sm.STATUS_ERROR, log)


def _print_list_summary(done, skipped, failed, not_run, no_submit) -> None:
    ids = lambda xs: f"（{', '.join(xs)}）" if xs else ""
    print("\n── 結果 ──")
    print(f"  {'入力完了（未送信）' if no_submit else '出品完了'}: {len(done)}件{ids(done)}")
    print(f"  スキップ: {len(skipped)}件{ids(skipped)}  … 理由はシートの「ログ」列")
    print(f"  エラー  : {len(failed)}件{ids(failed)}  … ステータス「{sm.STATUS_ERROR}」。理由はシートの「ログ」列")
    if not_run:
        print(f"  未処理  : {len(not_run)}件{ids(not_run)}  … ステータスは「{sm.STATUS_APPROVED}」のまま。もう一度 list を実行してください")


MODES = {
    "process": ("③④ 画像補正・背景除去", run_process),
    "generate": ("⑤ Geminiで出品内容とAI参考価格を生成", run_generate),
    "list": ("⑦ 承認済みの商品を自動入力", run_list),
    "show": ("出品した商品のページを開く", run_show),
    "all": ("③④⑤ 画像処理 → 内容生成", None),
}


def choose_mode() -> str:
    keys = list(MODES)
    print("モードを選んでください:")
    for i, key in enumerate(keys, start=1):
        print(f"  {i}. {key:9s} {MODES[key][0]}")
    while True:
        answer = input("番号> ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(keys):
            return keys[int(answer) - 1]
        if answer in MODES:
            return answer


def main(argv=None):
    parser = argparse.ArgumentParser(description="フリマ出品の自動化ツール")
    parser.add_argument("mode", nargs="?", choices=MODES)
    parser.add_argument("--item", action="append", help="対象の管理ID（複数指定可）")
    parser.add_argument("--no-bg", action="store_true", help="背景除去をしない")
    parser.add_argument("--headless", action="store_true", help="ブラウザを表示しない")
    parser.add_argument("--no-submit", action="store_true", help="入力だけして送信しない")
    parser.add_argument("--no-sheet", action="store_true", help="スプレッドシートを使わない")
    parser.add_argument("--close", action="store_true", help="list が終わったらブラウザを閉じる（初期設定は開いたまま）")
    parser.add_argument("--open", action="store_true", help="list で出品したあと、商品ページをブラウザで開く")
    parser.add_argument("--brand", help="ブランド（--no-sheet 用。指定するとシートの値より優先）")
    parser.add_argument("--note", help="補足情報（--no-sheet 用。指定するとシートの値より優先）")
    parser.add_argument("--no-lens", action="store_true", help="画像検索（参考定価の調査）をしない")
    parser.add_argument("--lens-processed", action="store_true", help="画像検索に加工後の画像を使う")
    args = parser.parse_args(argv)

    mode = args.mode or choose_mode()
    if mode == "all":
        run_process(args)
        run_generate(args)
    else:
        MODES[mode][1](args)


if __name__ == "__main__":
    # Windows の文字コード(cp932)で記号が出せずに落ちるのを防ぐ
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n中断しました")
