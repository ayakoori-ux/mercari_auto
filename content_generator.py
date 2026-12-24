"""⑤ Gemini で商品画像から出品内容（タイトル・説明文・カテゴリ・状態・価格）を生成する。"""
import re
import unicodedata
from enum import Enum
from pathlib import Path

from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

import config


class Category(str, Enum):
    LADIES = "レディース"
    MENS = "メンズ"
    KIDS = "ベビー・キッズ"
    INTERIOR = "インテリア・住まい・小物"
    BOOKS = "本・音楽・ゲーム"
    HOBBY = "おもちゃ・ホビー・グッズ"
    COSME = "コスメ・香水・美容"
    ELECTRONICS = "家電・スマホ・カメラ"
    SPORTS = "スポーツ・レジャー"
    HANDMADE = "ハンドメイド"
    TICKET = "チケット"
    CAR = "自動車・オートバイ"
    OTHER = "その他"


class Condition(str, Enum):
    NEW = "新品、未使用"
    LIKE_NEW = "未使用に近い"
    GOOD = "目立った傷や汚れなし"
    FAIR = "やや傷や汚れあり"
    POOR = "傷や汚れあり"
    BAD = "全体的に状態が悪い"


class Confidence(str, Enum):
    HIGH = "高"
    MEDIUM = "中"
    LOW = "低"


class Listing(BaseModel):
    title: str = Field(description="商品名。検索されやすい語（ブランド・品名・色・サイズ）を含め40文字以内")
    description: str = Field(description="商品説明。「項目：内容」の行で。同じ項目（特に「状態」）は1回だけ。1000文字以内")
    category: Category
    condition: Condition
    price: int = Field(description="AI参考価格。中古相場を踏まえた販売価格（円）。300〜9999999")
    price_reason: str = Field(description="価格の根拠。何を手がかりに、どう見積もったかを100文字程度で")
    confidence: Confidence = Field(description="価格の自信度")


PROMPT = """\
あなたはフリマアプリの出品代行のプロです。
添付の商品写真と出品者からの情報をもとに、出品情報を作成してください。

ルール:
- 写真から読み取れない情報（サイズ・寸法・素材・型番・付属品など）は推測で書かない。
  その項目は説明文に「サイズ：{mark}」「付属品：{mark}」のように {mark} と書き、出品者が後で埋められるようにする
  （商品名には書かない）。
- 商品名は品名・色・素材など分かることだけで作る。記号や注意書きは入れない。
- ブランドは出品者が入力した場合だけ商品名・説明文に書く。写真のロゴなどから推測したブランド名は書かない。
- 「推定ブランド（未確認）」は画像検索からの推測なので、商品名・説明文には書かない（英字・カタカナとも）。
  説明文には「ブランド：{mark}」と書く。価格を考える目安にだけ使い、価格の根拠に「推定ブランド」と明記する。
- 説明文は「項目：内容」の行で書き、同じ項目を2回書かない。商品の状態は「状態：」の1行だけにまとめる。
- 傷や汚れが見える場合は説明文に正直に書く。
- 「即購入OKです。」「ペットなし・禁煙環境で保管していました。」など、事実か分からないことは書かない。

価格（AI参考価格）の決め方:
- 定価・購入価格が分かる場合は、それを基準に、購入時期からの経過と商品の状態で下げる。
- 参考定価（画像検索）は出品者が確認していない値なので、目安として使い、価格の根拠にその旨を書く。
- ブランドが分かる場合は、そのブランドの中古相場を考える。
- 手がかりが少ないときは控えめな価格にし、自信度を「低」にする。
- 価格の根拠には、使った手がかり（定価・経過年数・状態・ブランドなど）を具体的に書く。
- 自信度: 定価やブランドなど手がかりが十分なら「高」、一部なら「中」、写真だけなら「低」。

出品者からの情報:
{info}
"""


_client: genai.Client | None = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        config.require("GEMINI_API_KEY", config.GEMINI_API_KEY)
        # 混雑(503)や回数制限(429)のときは待ってから自動で再試行する
        _client = genai.Client(
            api_key=config.GEMINI_API_KEY,
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=5, initial_delay=2.0, max_delay=30.0),
            ),
        )
    return _client


def build_info(brand="", list_price="", purchased="", note="", ref_price=None, ref_url="",
               est_brand="") -> str:
    """出品者が入力した情報を Gemini 向けの文章にまとめる。
    人が「定価・購入価格」を入力していれば、画像検索の参考定価より優先する。"""
    lines = [f"- ブランド: {brand}" if brand else "- ブランド: （未入力）"]
    if not brand and est_brand:
        lines.append(f"- 推定ブランド: {est_brand}（未確認）")
    if list_price:
        lines.append(f"- 定価・購入価格（出品者が入力）: {list_price}")
    elif ref_price:
        lines.append(f"- 参考定価（画像検索で見つけた新品価格・出品者は未確認）: {ref_price:,}円"
                     + (f"（{ref_url}）" if ref_url else ""))
    else:
        lines.append("- 定価・購入価格: （不明）")
    lines.append(f"- 購入時期: {purchased}" if purchased else "- 購入時期: （未入力）")
    if note:
        lines.append(f"- 備考: {note}")
    return "\n".join(lines)


def generate_listing(image_paths: list[Path], brand: str = "", list_price: str = "",
                     purchased: str = "", note: str = "", ref_price: int | None = None,
                     ref_url: str = "", est_brand: str = "") -> Listing:
    """画像（最大5枚）と出品者が入力した情報・画像検索の参考定価から出品内容を作る。"""
    if not image_paths:
        raise ValueError("画像がありません")

    images = [Image.open(p) for p in image_paths[:5]]  # 多すぎるとコストが増えるので5枚まで
    info = build_info(str(brand).strip(), str(list_price).strip(), str(purchased).strip(),
                      str(note).strip(), ref_price, ref_url, str(est_brand).strip())

    response = _get_client().models.generate_content(
        model=config.GEMINI_MODEL,
        contents=[PROMPT.format(info=info, mark=config.REQUIRED_MARK), *images],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Listing,
            temperature=0.4,
        ),
    )
    listing = response.parsed
    if not isinstance(listing, Listing):
        listing = Listing.model_validate_json(response.text)

    listing.description = dedupe_description(listing.description)
    if est_brand and not str(brand).strip():
        listing.title = remove_word(listing.title, str(est_brand))
    return listing


# 同じ意味の項目名（「商品の状態」と「状態」など）はまとめて1回にする
_LABEL_ALIASES = {"商品の状態": "状態", "状態について": "状態", "コンディション": "状態"}
# 「状態：〜」「・状態: 〜」「【状態】〜」の形の項目名を拾う
_LABEL_RE = re.compile(r"^[\s・\-*●■◆]*(?:【([^】]{1,12})】|\[([^\]]{1,12})\]|([^：:【】\[\]]{1,12}?)\s*[：:])")


def dedupe_description(text: str) -> str:
    """「項目：内容」の行で、同じ項目が2回目以降に出てきたら削る。"""
    seen, out = set(), []
    for line in text.splitlines():
        m = _LABEL_RE.match(line)
        if m:
            label = next(g for g in m.groups() if g).strip()
            label = _LABEL_ALIASES.get(label, label)
            if label == config.REQUIRED_MARK.strip("【】"):
                out.append(line)   # 【要入力】で始まる行は見出しではないので削らない
                continue
            if label in seen:
                continue
            seen.add(label)
        out.append(line)
    return "\n".join(out)


def remove_word(title: str, word: str) -> str:
    """商品名から推定ブランドの文字（大文字小文字・アクセント違いも）を取り除く。"""
    if not word:
        return title
    pattern = re.escape(_latin_plain(word))
    cleaned = re.sub(pattern, "", _latin_plain(title), flags=re.IGNORECASE)
    if cleaned == _latin_plain(title):
        return title  # 含まれていなければ元のまま
    return " ".join(cleaned.split())


def _latin_plain(text: str) -> str:
    """英字のアクセントだけ外す（È→E）。日本語の濁点などはそのまま残す。"""
    out = []
    for ch in text:
        if "LATIN" in unicodedata.name(ch, ""):
            ch = unicodedata.normalize("NFKD", ch)[0]
        out.append(ch)
    return "".join(out)
