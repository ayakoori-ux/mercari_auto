"""画像検索で「参考定価」を調べる。

流れ:
  1. メイン画像（images/processed/<管理ID>/ の1枚目）を ImgBB に一時アップロード（10分で自動削除）
  2. その URL を SerpApi の Google Lens API に渡して似た商品を探す
  3. 価格つきの候補を上位5件取り出す
  4. 候補とブランド・備考を Gemini に渡し、同じ商品か・定価（新品の正規価格）はいくらかを判断させる

どこかで失敗しても例外は外に出さず、空の結果（理由つき）を返す。
APIキーは画面・ログ・エラーメッセージに出さない。
"""
import base64
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

import config
from content_generator import Confidence, _get_client

IMGBB_URL = "https://api.imgbb.com/1/upload"
SERPAPI_URL = "https://serpapi.com/search.json"
TIMEOUT = 60


# ---------------------------------------------------------------- 結果の入れ物
@dataclass
class Candidate:
    no: int
    title: str
    price: str          # 表示用（例: "¥462,000"）
    amount: float | None
    currency: str
    source: str         # ショップ名
    link: str
    verdict: str = ""   # Gemini の確認結果（例: "同一○ ブランド○ 正規価格× 販売元○"）
    brand: str = ""     # Gemini が読み取った候補のブランド

    def line(self) -> str:
        text = f"{self.no}) {self.title} / {self.price} / {self.source} / {self.link}"
        return text + (f"\n   → {self.verdict}" if self.verdict else "")


@dataclass
class ResearchResult:
    reference_price: int | None = None   # 参考定価（判断できなければ None）
    reference_url: str = ""
    match_confidence: str = ""           # 高 / 中 / 低
    judgement: str = ""                  # Gemini の判断理由
    candidates: list[Candidate] = field(default_factory=list)
    error: str = ""                      # 失敗・スキップの理由
    estimated_brand: str = ""            # 候補に多く出たブランド（ブランド未入力のときだけ）
    estimated_brand_count: int = 0
    resale_price: int | None = None      # 参考販売価格（同じ商品だが定価ではない価格。例: BUYMA）
    resale_url: str = ""

    def memo(self) -> str:
        """シートの「検索候補メモ」に書く文章。"""
        parts = []
        if self.error:
            parts.append(f"[画像検索] {self.error}")
        if self.candidates:
            parts.append("候補:\n" + "\n".join(c.line() for c in self.candidates))
        if self.judgement:
            parts.append(f"判断: {self.judgement}")
        if self.estimated_brand:
            parts.append(f"推定ブランド: {self.estimated_brand}（上位{len(self.candidates)}件中"
                         f"{self.estimated_brand_count}件・未確認）")
        if self.resale_price:
            parts.append(f"参考販売価格（定価ではありません）: ¥{self.resale_price:,} {self.resale_url}")
        return "\n".join(parts)[:2000]


# ---------------------------------------------------------------- キーを隠す
def _secrets() -> list[str]:
    return [k for k in (config.IMGBB_API_KEY, config.SERPAPI_KEY, config.GEMINI_API_KEY) if k]


def _safe(message) -> str:
    """エラーメッセージなどから APIキーの文字列を伏せる。"""
    text = str(message)
    for secret in _secrets():
        text = text.replace(secret, "***")
    return text[:300]


# ---------------------------------------------------------------- 利用回数（月ごと）
def _load_usage() -> dict:
    try:
        return json.loads(config.LENS_USAGE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def usage_this_month() -> int:
    return int(_load_usage().get(datetime.now().strftime("%Y-%m"), 0))


def _count_usage() -> int:
    usage = _load_usage()
    month = datetime.now().strftime("%Y-%m")
    usage[month] = int(usage.get(month, 0)) + 1
    config.LENS_USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.LENS_USAGE_PATH.write_text(json.dumps(usage, ensure_ascii=False, indent=1), encoding="utf-8")
    return usage[month]


# ---------------------------------------------------------------- 1. ImgBB
def upload_image(path: Path) -> str:
    """画像を ImgBB に一時アップロードして URL を返す。キーは URL ではなく本文で送る。"""
    data = {
        "key": config.IMGBB_API_KEY,
        "image": base64.b64encode(path.read_bytes()).decode("ascii"),
    }
    resp = requests.post(IMGBB_URL, params={"expiration": config.IMGBB_EXPIRATION}, data=data, timeout=TIMEOUT)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code != 200 or not body.get("success"):
        detail = (body.get("error") or {}).get("message", "") if isinstance(body.get("error"), dict) else body.get("error", "")
        raise RuntimeError(f"ImgBB アップロード失敗 (HTTP {resp.status_code}) {detail}")
    return body["data"]["url"]


# ---------------------------------------------------------------- 2-3. Google Lens
def build_query(brand: str = "", note: str = "") -> str:
    """ブランドがあるときだけ、ブランド名（＋備考）で検索を絞り込む語を作る。"""
    brand, note = str(brand).strip(), " ".join(str(note).split())
    if not brand:
        return ""
    return f"{brand} {note}".strip()[: config.LENS_QUERY_MAX_CHARS]


def search_lens(image_url: str, query: str = "") -> list[Candidate]:
    """Google Lens で探し、価格つきの候補を上位から取り出す。"""
    params = {
        "engine": "google_lens",
        "url": image_url,
        "hl": "ja",
        "country": "jp",
        "api_key": config.SERPAPI_KEY,
    }
    if query:
        params["q"] = query
        print(f"  画像検索の絞り込み: {query}")
    used = _count_usage()  # 失敗しても数える（無料枠を超えないよう安全側に）
    print(f"  画像検索: 今月 {used}/{config.LENS_MONTHLY_LIMIT} 回目")
    resp = requests.get(SERPAPI_URL, params=params, timeout=TIMEOUT)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or body.get("error"):
        raise RuntimeError(f"Google Lens 検索失敗 (HTTP {resp.status_code}) {body.get('error', '')}")

    candidates = []
    for match in body.get("visual_matches", []):
        price = match.get("price")
        if not price:
            continue
        candidates.append(Candidate(
            no=len(candidates) + 1,
            title=str(match.get("title", "")),
            price=str(price.get("value", "")),
            amount=price.get("extracted_value"),
            currency=str(price.get("currency", "")),
            source=str(match.get("source", "")),
            link=str(match.get("link", "")),
        ))
        if len(candidates) >= config.LENS_MAX_CANDIDATES:
            break
    return candidates


# ---------------------------------------------------------------- 4. Gemini の判断
class CandidateCheck(BaseModel):
    no: int = Field(description="候補の番号")
    brand: str = Field(description="候補の商品のブランド名を英字の公式表記で（例: HERMES）。分からなければ空文字")
    same_product: bool = Field(description="写真の商品と同じ商品（同じモデル・デザイン）か")
    brand_matches: bool = Field(description="出品者が入力したブランドと一致するか（ブランド未入力なら写真から矛盾がなければ true）")
    new_regular_price: bool = Field(description="新品の正規価格か（中古・アウトレット・セール・代理購入の価格は false）")
    trustworthy_shop: bool = Field(description="公式・正規取扱店など信頼できる販売元か（偽物の可能性があれば false）")
    note: str = Field(description="この候補についての一言")


class Judgement(BaseModel):
    checks: list[CandidateCheck] = Field(description="すべての候補についての確認結果")
    adopted_no: int = Field(description="定価として採用する候補の番号。4つの確認がすべて true の候補だけ。なければ 0")
    match_confidence: Confidence = Field(description="採用した候補（なければ最も近い候補）が同じ商品だと言える自信度")
    reason: str = Field(description="判断の理由を150文字程度で")


JUDGE_PROMPT = """\
あなたはブランド品・衣料品の価格調査の担当者です。
添付の商品写真と、画像検索で見つかった候補を見比べて判断してください。

出品者からの情報:
- ブランド: {brand}
- 備考: {note}

画像検索の候補（番号) 商品名 / 価格 / ショップ / URL）:
{candidates}

判断のルール:
- 写真の商品と「同じ商品（同じモデル・デザイン）」と思われる候補だけを選ぶ。似ているだけの別商品は選ばない。
- 定価は、同じ商品の「新品の正規価格（ブランド公式や正規取扱店の価格）」だけを採用する。
- 中古品の価格（中古・USED・ユーズド・古着・リユース店・フリマ・オークション）は定価として採用しない。
- アウトレット・セール・値下げ後の価格、BUYMA などの代理購入（パーソナルショッパー）の価格も定価ではない。
- ブランドが入力されている場合、別ブランドの候補は採用しない。
- ブランドの相場から見て極端に安い、見慣れないショップなど、偽物の可能性がある候補は採用しない。
- 日本円以外の価格は換算せず、定価として採用しない。
- 候補ごとに4つの確認（同じ商品か・ブランド一致・新品の正規価格か・信頼できる販売元か）をしてから、
  すべて true の候補だけを adopted_no に選ぶ。確信が持てないときは adopted_no を 0 にする。無理に決めない。
"""


def judge(image_path: Path, candidates: list[Candidate], brand: str, note: str) -> Judgement:
    prompt = JUDGE_PROMPT.format(
        brand=brand or "（未入力）",
        note=note or "（なし）",
        candidates="\n".join(c.line() for c in candidates),
    )
    response = _get_client().models.generate_content(
        model=config.GEMINI_MODEL,
        contents=[prompt, Image.open(image_path)],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Judgement,
            temperature=0.1,
        ),
    )
    result = response.parsed
    if not isinstance(result, Judgement):
        result = Judgement.model_validate_json(response.text)
    return result


def _brand_key(name: str) -> str:
    """ブランド名を比べやすい形にする（Hermès / HERMES / hermes → HERMES）。"""
    text = unicodedata.normalize("NFKD", str(name))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^0-9A-Za-z\u3040-\u30ff\u4e00-\u9fff]", "", text).upper()


def estimate_brand(candidates: list[Candidate]) -> tuple[str, int]:
    """候補に多く出たブランド（LENS_BRAND_MIN_COUNT 件以上）を返す。なければ ("", 0)。"""
    keys = [_brand_key(c.brand) for c in candidates if _brand_key(c.brand)]
    if not keys:
        return "", 0
    key, count = Counter(keys).most_common(1)[0]
    if count < config.LENS_BRAND_MIN_COUNT:
        return "", 0
    name = next(c.brand.strip() for c in candidates if _brand_key(c.brand) == key)
    return name, count


def _is_yen(c: Candidate) -> bool:
    return c.currency in ("¥", "￥", "JPY", "円") or c.price.startswith(("¥", "￥"))


# ---------------------------------------------------------------- まとめ
def research(image_path: Path, brand: str = "", note: str = "") -> ResearchResult:
    """参考定価を調べる。失敗しても例外を出さず、error に理由を入れて返す。"""
    result = ResearchResult()
    if not config.IMGBB_API_KEY or not config.SERPAPI_KEY:
        result.error = "IMGBB_API_KEY または SERPAPI_KEY が .env にないため検索しませんでした"
        return result
    if usage_this_month() >= config.LENS_MONTHLY_LIMIT:
        result.error = (f"今月の検索回数が上限 {config.LENS_MONTHLY_LIMIT} 回に達したため検索しませんでした"
                        f"（記録: {config.LENS_USAGE_PATH.name}）")
        print(f"  ⚠ {result.error}")
        return result

    try:
        url = upload_image(image_path)
        result.candidates = search_lens(url, build_query(brand, note))
    except Exception as e:  # 通信エラーなど。キーが混ざらないよう伏せてから記録する
        result.error = _safe(e) if not isinstance(e, requests.RequestException) else f"通信エラー: {type(e).__name__}"
        return result

    if not result.candidates:
        result.error = "価格つきの候補が見つかりませんでした"
        return result

    try:
        j = judge(image_path, result.candidates, brand, note)
    except Exception as e:
        result.error = f"候補の判断に失敗: {_safe(e)}"
        return result

    result.match_confidence = j.match_confidence.value
    result.judgement = j.reason
    checks = {c.no: c for c in j.checks}
    mark = lambda ok: "○" if ok else "×"
    for c in result.candidates:
        if (k := checks.get(c.no)):
            c.brand = k.brand
            c.verdict = (f"同一{mark(k.same_product)} ブランド{mark(k.brand_matches)} "
                         f"正規価格{mark(k.new_regular_price)} 販売元{mark(k.trustworthy_shop)} {k.note}")
    adopted = next((c for c in result.candidates if c.no == j.adopted_no), None)
    check = checks.get(j.adopted_no)

    # 採用の条件をプログラム側でも確かめる（AIの判断の食い違い対策）
    problem = ""
    if adopted is None:
        problem = ""  # 採用なし
    elif check is None or not all([check.same_product, check.brand_matches,
                                   check.new_regular_price, check.trustworthy_shop]):
        problem = f"候補{adopted.no}は確認項目を満たさないため定価は不採用"
    elif result.match_confidence == "低":
        problem = "一致の自信度が低いため定価は不採用"
    elif not _is_yen(adopted) or not adopted.amount:
        problem = f"候補{adopted.no}は日本円の価格ではないため定価は不採用"

    if adopted and not problem:
        result.reference_price = int(round(adopted.amount))   # 金額は候補の表示価格そのもの
        result.reference_url = adopted.link
    elif problem:
        result.judgement += f"（{problem}）"

    # 同じ商品だが定価ではない価格（BUYMA などの転売・代行）は「参考販売価格」として別に記録する
    for c in result.candidates:
        k = checks.get(c.no)
        if (k and k.same_product and k.brand_matches and not k.new_regular_price
                and c.link != result.reference_url and _is_yen(c) and c.amount):
            result.resale_price = int(round(c.amount))
            result.resale_url = c.link
            break

    # ブランドが未入力なら、候補に多く出たブランドを「推定ブランド」にする（人が確認する）
    if not str(brand).strip():
        result.estimated_brand, result.estimated_brand_count = estimate_brand(result.candidates)
    return result
