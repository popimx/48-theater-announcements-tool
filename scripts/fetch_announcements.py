#!/usr/bin/env python3
"""公式発表のお知らせ（公開版）の取得スクリプト。

AKB48・SKE48・NMB48・HKT48・NGT48・STU48 の公式発表のうち、劇場公演の
スケジュール／出演メンバー／休演に関するものだけを集めて、リポジトリ直下に
announcements.json と feed.xml (RSS 2.0) を生成・更新する。

- 既存の announcements.json があれば読み込み、新規・更新分だけ本文を取得して
  統合する（全置換で既存を消さない）。最大300件保持。
- 新規追加分は new_items.json（通知用の一時ファイル）にも書く。
- 別URLで再掲された同じ発表（グループ・種類・タイトル・発表日時・
  本文がすべて同じ）は新規追加も通知もしない。既に入った重複は消す。
- EXCLUDED_URLS の発表は一覧に入れず、再取得でも戻さない。
- resend_request.json に既存発表の id と新しい requestId を書くと、
  次回取得時にその発表を通知用として1回だけ new_items.json に入れる
  （通知が届かなかった発表の再送・動作確認用）。
- 変更がなければ announcements.json / feed.xml は書き換えない
  （mtime も内容も）。new_items.json は毎回書く（新規がなければ []）。
- 取得失敗（429等）はそのグループを諦めて次回に回す。全体は失敗させない。

取得ルールと本文整形は個人用ツール「公式発表のお知らせ」と同じ。
ただし NMB48「シゲカズです」公演は公開版では入れる。

Python 標準ライブラリのみ。GitHub Actions (ubuntu-latest) の python3 で動く。
"""

import argparse
import hashlib
import html as html_mod
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

GROUPS = ["AKB48", "SKE48", "NMB48", "HKT48", "NGT48", "STU48"]
MAX_ITEMS = 300
FEED_ITEMS = 50
USER_AGENT = (
    "Mozilla/5.0 (compatible; 48-theater-announcements-tool/1.0; "
    "+https://github.com/popimx/48-theater-announcements-tool)"
)
REQUEST_INTERVAL_SEC = 0.5
# NGT48公式（boosty）は GitHub Actions からの直接取得が403で弾かれるため、
# NGT48分だけ Cloudflare Worker 経由で取得する（worker-ngt/ 参照）。
NGT_FETCH_PROXY = "https://48-theater-ngt-fetch.popimx.workers.dev/"
REQUEST_TIMEOUT_SEC = 20
DEFAULT_SITE_URL = "https://popimx.github.io/48-theater-announcements-tool/"

# 同じ内容が別URLで再掲されて重複通知になった発表の、後から出た
# 別URL側。15時の元の記事（entry-12988114291）は残し、こちらは
# 一覧に入れず再取得でも戻さない。
EXCLUDED_URLS = {
    "https://ameblo.jp/nmb48/entry-12988129021.html",
}

JST = timezone(timedelta(hours=9))
UTC = timezone.utc

_last_request_at = 0.0


def log(message):
    print(message, file=sys.stderr)


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def fetch_text(url):
    """GET して本文テキストを返す。失敗は例外（呼び出し側でグループ単位に諦める）。

    一時的な失敗（接続エラー・タイムアウト・403・5xx）は、ブラウザの
    User-Agent に替えて最大2回まで再試行する。429（レート制限）は
    再試行せずそのまま諦める。"""
    global _last_request_at
    last_exc = None
    for attempt in range(3):
        wait = REQUEST_INTERVAL_SEC - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()
        headers = {"User-Agent": USER_AGENT if attempt == 0
                   else BROWSER_USER_AGENT,
                   "Accept-Language": "ja,en;q=0.8"}
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(
                    req, timeout=REQUEST_TIMEOUT_SEC) as res:
                charset = res.headers.get_content_charset() or "utf-8"
                return res.read().decode(charset, "replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 429 or not (exc.code == 403 or exc.code >= 500):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_exc = exc
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise last_exc


def fetch_ngt_text(url):
    """NGT48公式ページを取得する。Worker経由を優先し、失敗したら直接取得。"""
    from urllib.parse import quote
    proxy_url = NGT_FETCH_PROXY + "?url=" + quote(url, safe="")
    last_exc = None
    for attempt in range(2):
        try:
            return fetch_text(proxy_url)
        except Exception as exc:
            last_exc = exc
    log(f"  NGT48 Worker経由取得失敗 {url}: {last_exc}（直接取得を試します）")
    return fetch_text(url)


# ---------- テキスト変換 ----------

def decode_entities(s):
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", s)
    return html_mod.unescape(s).replace("\xa0", " ")


def clean_text(html):
    return re.sub(r"\s+", " ", decode_entities(re.sub(r"<[^>]+>", " ", html))).strip()


def html_to_body_text(html):
    """HTML断片を、改行・段落を保った読みやすい本文テキストにする。"""
    no_scripts = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    no_scripts = re.sub(r"<style[\s\S]*?</style>", " ", no_scripts, flags=re.I)
    with_breaks = re.sub(
        r"<br[^>]*>|</p>|</div>|</li>|</tr>|</h\d>", "\n", no_scripts, flags=re.I
    )
    with_breaks = re.sub(r"</(?:td|th)>", " ", with_breaks, flags=re.I)
    # インラインタグ（SKE48のWord貼り付け本文で数字・文字を囲むspan等）では
    # 空白を入れない。「1月5日」「チームKⅡ」がそのまま残り、本文中の実在の
    # 空白（チームE 「RESET」）も保たれる。
    text = decode_entities(re.sub(r"<[^>]+>", "", with_breaks))
    lines = [re.sub(r"[ \t　]+", " ", line).strip() for line in text.split("\n")]
    out = []
    for line in lines:
        if line:
            out.append(line)
        elif out and out[-1] != "":
            out.append("")
    return "\n".join(out).strip()


BODY_CONTAINER_CLASS = {
    "AKB48": "skin-entryBody",
    "SKE48": "section--detail",
    "NMB48": "skin-entryBody",
    "HKT48": "skin-entryBody",
    "NGT48": "card-body",
    "STU48": "section--detail",
}


def container_html(html, class_name):
    """class に class_name を含む最初の要素の内側HTML。"""
    m = re.search(
        r'<(div|section|article|main)[^>]*class="[^"]*'
        + re.escape(class_name) + r'[^"]*"[^>]*>',
        html,
    )
    if not m:
        return None
    tag = m.group(1)
    start = m.end()
    depth = 1
    for tm in re.finditer(r"<(/?)" + tag + r"(?:\s[^>]*)?>", html[start:]):
        depth += -1 if tm.group(1) else 1
        if depth == 0:
            return html[start:start + tm.start()]
    return html[start:]


BODY_JUNK_LINES = {
    "SHARE", "BACK", "Normal", "false", "EN-US", "JA", "X-NONE",
    "MicrosoftInternetExplorer4", "お知らせ", "公演", "イベント", "メディア",
    "リリース", "チケット", "グッズ", "ファンクラブ", "その他", "スケジュール",
}


def clean_body_text(text, title):
    # Word貼り付けのゴミ行（SKE48本文の途中に入る）を段落の空行を保って除く。
    lines = [
        line for line in text.split("\n")
        if line not in BODY_JUNK_LINES and not re.fullmatch(r"\d{1,2}", line)
    ]

    def is_header_line(line):
        return (
            line == ""
            or line == title
            or line in BODY_JUNK_LINES
            or re.fullmatch(
                r"\d{4}[./]\d{1,2}[./]\d{1,2}(\s+\d{1,2}:\d{2})?(\s+NEW)?", line)
            or re.fullmatch(r"\d+", line)
        )

    while lines and is_header_line(lines[0]):
        lines.pop(0)
    while lines and lines[-1] in ("", "SHARE", "BACK"):
        lines.pop()
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return body or None


def extract_body(html, group, title):
    """公式詳細ページから本文テキストを取り出す（カテゴリ/日付/タイトルの
    繰り返しと SHARE/BACK を除く）。取れなければ None。"""
    container = container_html(html, BODY_CONTAINER_CLASS[group])
    if not container:
        return None
    return clean_body_text(html_to_body_text(container), title)


def normalize_ske_line(line):
    """インラインタグで空白が入っていた頃の本文の空白の乱れを直す。"""
    line = re.sub(r"^■\s+(?=\d)", "■", line)
    line = re.sub(r"(\d)\s+(?=[月日])", r"\1", line)
    line = re.sub(r"(?<=月)\s+(?=\d)", "", line)
    line = re.sub(r"チーム\s+([A-Z])", r"チーム\1", line)
    line = re.sub(r"([A-Z])\s+(?=Ⅱ)", r"\1", line)
    line = re.sub(r"＜\s*(\d{1,2}[:;]\d{2})\s*開演＞", r"＜\1開演＞", line)
    line = re.sub(r"「\s+", "「", line)
    line = re.sub(r"\s+」", "」", line)
    line = re.sub(r"^【\s*(休演|出演|不参加)\s*】\s*", r"【\1】", line)
    return line


# ---------- 分類 ----------

def classify(title, group):
    """タイトルから category (schedule|members|absence) を判定する。
    対象外なら None。"""
    # 前座のお知らせは全グループ対象外。
    if "前座" in title:
        return None
    # 物販のみの案内は対象外（休演・メンバー変更を含むものは入れる）。
    if "物販" in title and "休演" not in title and "メンバー変更" not in title:
        return None
    if group == "AKB48":
        # AKB48は月次スケジュール更新と休演情報だけ。休演は
        # 本日の劇場公演・休演メンバーのお知らせと、代役が出る場合の
        # 本日の劇場公演・出演メンバー変更のお知らせの2形式で、
        # どちらも absence。公演のご案内等は除外。
        if "休演" in title:
            return "absence"
        if "メンバー変更" in title:
            return "absence"
        if "不参加" in title and ("公演" in title or "劇場" in title):
            return "absence"
        if "スケジュール" in title and (
            "公演" in title or "劇場" in title or "更新" in title
        ):
            return "schedule"
        return None
    if group == "SKE48":
        # SKE48はニュースのスケジュール更新・出演メンバー変更・休演だけ。
        # 週次スケジュール更新は公演実施・募集のお知らせ形式、
        # メンバー変更は公演出演メンバー変更のお知らせ形式。
        # 公式サイトのスケジュール表示（次回の劇場公演の曜日バッジ付き
        # リンク等）は取得元自体がニュース一覧のみなので入ってこない。
        if "休演" in title:
            return "absence"
        if "不参加" in title and ("公演" in title or "劇場" in title):
            return "absence"
        if "出演メンバー" in title or "メンバー変更" in title:
            return "members"
        if (
            "公演実施" in title
            or ("公演" in title and "実施・募集" in title)
            or "公演スケジュール" in title
            or ("スケジュール" in title
                and ("公演" in title or "劇場" in title or "更新" in title))
        ):
            return "schedule"
        return None
    if group == "STU48":
        # STU48はチケット販売の案内でも本文に出演メンバーが載るので、
        # 日付付き公演を名指しする発表はその公演の出演メンバー発表として
        # 扱う。同じ公演の後続の発表は一番最初の発表だけ残す。
        if (
            "休演" not in title
            and "メンバー変更" not in title
            and "出演メンバー追加" not in title
            and stu_title_has_performance(title)
        ):
            return "members"
    # 払戻し・振替のみの案内は除外（スケジュール／出演メンバー／休演／
    # メンバー変更／開催決定を含むものは入れる）。
    if ("払戻し" in title or "払い戻し" in title or "振替" in title) and not any(
            k in title for k in ["スケジュール", "出演メンバー", "休演",
                                 "メンバー変更", "開催決定"]):
        return None
    strong = (
        "公演スケジュール" in title
        or "出演メンバー" in title
        or "休演" in title
        or "メンバー変更" in title
        or "公演実施" in title
        or "開催決定" in title
        or ("公演" in title and "生誕祭" in title)
    )
    # チケット販売・受付・グッズのみの案内は除外（スケジュール／
    # 出演メンバー／休演／メンバー変更／開催決定を含むものは入れる）。
    ticket_only = not strong and any(
        k in title
        for k in ["チケット", "受付", "販売", "グッズ", "配信開始", "先着",
                  "申し込み", "申込", "ご来場"]
    )
    if ticket_only:
        return None
    if "休演" in title:
        return "absence"
    if "不参加" in title and ("公演" in title or "劇場" in title):
        return "absence"
    if "出演メンバー" in title or "メンバー変更" in title:
        return "members"
    if (
        "公演スケジュール" in title
        or "公演予定" in title
        or "公演のご案内" in title
        or "劇場公演" in title
        or "公演実施" in title
        or ("公演" in title and "実施・募集" in title)
        or ("スケジュール" in title
            and ("公演" in title or "劇場" in title
                 or re.search(r"[ヶか]月", title)))
        or ("公演" in title and ("生誕祭" in title or "開催決定" in title))
    ):
        return "schedule"
    return None


# ---------- STU48 公演の同一性 / 重複判定 ----------
# 同じ公演（同じ日付と演目）の発表が複数ある場合は一番最初の発表だけ残す。
# スケジュール発表と出演メンバー発表は同じ重複判定の土俵で比べる。
# 休演・メンバー変更・出演メンバー追加は対象外（常に残し、公演も覆わない）。

STU_TITLE_STAGE = re.compile(
    r"(\d{1,2})月(\d{1,2})日(?:\([^)]*\))?[^、]*?「([^」]+)」公演"
    r"(?:〜([^〜]+)〜)?"
)
STU_TITLE_SHOWCASE = re.compile(
    r"(\d{1,2})月(\d{1,2})日(?:\([^)]*\))?[^、]*?(SHOWCASE LIVE[^、]*?)"
    r"(?:開催決定|チケット|、|$)"
)


def stu_title_has_performance(title):
    return bool(STU_TITLE_STAGE.search(title) or STU_TITLE_SHOWCASE.search(title))


def _normalize_key_part(s):
    return re.sub(r"[\s　]+", "", s).strip()


def _performance_year(published_at, month):
    """発表日から公演の年を推定する（12月に発表される1月の公演は翌年）。"""
    base = published_at or datetime.now(UTC)
    jst = base.astimezone(JST)
    year, pub_month = jst.year, jst.month
    if month <= 3 and pub_month >= 10:
        return year + 1
    if month >= 10 and pub_month <= 3:
        return year - 1
    return year


def _performance_key(published_at, month, day, stage, event):
    return "%d-%d-%d|%s|%s" % (
        _performance_year(published_at, month), month, day,
        _normalize_key_part(stage), _normalize_key_part(event or ""),
    )


def stu_performance_keys_from_title(title, published_at):
    keys = []
    for m in STU_TITLE_STAGE.finditer(title):
        keys.append(_performance_key(published_at, int(m.group(1)),
                                     int(m.group(2)), m.group(3) or "",
                                     m.group(4)))
    for m in STU_TITLE_SHOWCASE.finditer(title):
        keys.append(_performance_key(published_at, int(m.group(1)),
                                     int(m.group(2)), m.group(3) or "", None))
    return list(dict.fromkeys(keys))


def stu_performance_keys_from_body(text, published_at):
    """月次スケジュール発表の本文に並ぶ公演。演目トークンは直前の日付
    トークンの日付を取る。"""
    keys = []
    month = day = 0
    token = re.compile(
        r"(\d{1,2})/(\d{1,2})\([^)]*\)|「([^」]+)」公演"
        r"(?:〜([^〜]+)〜)?")
    for m in token.finditer(text):
        if m.group(1) and m.group(2):
            month, day = int(m.group(1)), int(m.group(2))
        elif m.group(3) and month > 0:
            keys.append(_performance_key(published_at, month, day,
                                         m.group(3), m.group(4)))
    return list(dict.fromkeys(keys))


def stu_dedupe_entry(title, category, body, published_at):
    """STU48発表の形式と、それが覆う公演キー。重複判定の対象外なら None。
    スケジュール発表は本文から、それ以外はタイトルからキーを取る。"""
    if category == "absence":
        return None
    if "休演" in title or "メンバー変更" in title or "出演メンバー追加" in title:
        return None
    if "公演スケジュール" in title:
        keys = stu_performance_keys_from_body(body, published_at) if body else []
        return ("schedule", keys)
    keys = stu_performance_keys_from_title(title, published_at)
    if not keys:
        return None
    return ("members", keys)


def stu_duplicate_urls(candidates):
    """落とすURLの集合。古い順に見て、覆う公演がすべて既出の発表は
    重複として落とす。新しい公演を1つでも含む発表は残し、その公演
    すべてを覆う。candidates は url / published_at / keys の dict の列。"""
    def sort_key(c):
        at = c["published_at"].timestamp() if c["published_at"] else 0
        m = re.search(r"(\d+)/?$", c["url"])
        return (at, int(m.group(1)) if m else 0)

    covered = set()
    drop = set()
    for c in sorted(candidates, key=sort_key):
        if c["keys"] and all(k in covered for k in c["keys"]):
            drop.add(c["url"])
        else:
            covered.update(c["keys"])
    return drop


# ---------- 本文整形（グループ別指定形式） ----------
# 詳細表示用のプレーンテキスト。本文という見出しは付けず、公式URLは画面側で
# 末尾に付けるので body には含めない。どの形式にも当てはまらなければ
# 汎用抽出（公演名・日付・開演時刻・出演メンバーの行だけ）に落ちる。

def _body_lines(body):
    lines = [line.strip() for line in body.split("\n")]
    return [
        line for line in lines
        if line and line != "&nbsp;"
        and not re.fullmatch(r"[_―—\-=]{3,}", line)
    ]


def extract_akb_absence_summary(body):
    """AKB48休演情報: 休演の一文だけ。メンバー変更を伴う場合は休演文と
    これに伴い…の文と公演行・休演/出演の行。挨拶とお詫びは除く。"""
    lines = _body_lines(body)
    kept = []  # (line, kind) kind は sentence / performance / label
    after_member_label = False
    for line in lines:
        if re.search(r"お詫び|申し訳|ご理解とご了承", line):
            break
        if re.match(r"【(?:休演|出演|不参加)】", line):
            kept.append((line, "label"))
            after_member_label = False
        elif re.match(r"【出演メンバー】", line) or re.match(
                r"(?:出演メンバー|出演)[:：]\s*\S", line):
            kept.append((line, "label"))
            after_member_label = bool(
                re.fullmatch(r"【出演メンバー】\s*", line))
        elif (after_member_label and "。" not in line
              and len(re.findall(r"[・、]", line)) >= 2):
            kept.append((line, "label"))
            after_member_label = False
        elif (re.search(r"(?:これに伴い|それに伴い|下記のとおり|下記へと|以下のとおり)", line)
              and "変更" in line):
            kept.append((line, "sentence"))
            after_member_label = False
        elif (re.search(r"(?:休演|不参加)", line)
              and re.search(r"(?:出演予定|公演|劇場)", line)
              and "前座" not in line):
            kept.append((line, "sentence"))
            after_member_label = False
        elif (re.match(r"(?:\d{1,2}/\d{1,2}|\d{1,2}月\d{1,2}日)", line)
              and "公演" in line
              and re.search(r"\d{1,2}:\d{2}\s*開演", line)
              and "。" not in line):
            # 本文では開演時刻の前の全角スペースが半角に潰れているので戻す。
            kept.append((re.sub(r"\s+(\d{1,2}:\d{2}開演)", "　" + r"\1", line),
                         "performance"))
            after_member_label = False
        elif re.match(r"※", line) and re.search(
                r"(?:休演|不参加|一部出演|出演いたします|出演します)", line):
            kept.append((line, "sentence"))
            after_member_label = False
        elif (re.search(r"(?:代わりに|代役として)[^。]*(?:出演いたします|出演します)", line)
              or re.search(r"出演メンバー[^。]*変更", line)):
            kept.append((line, "sentence"))
            after_member_label = False
    if not any(kind == "sentence" for _, kind in kept):
        return None
    out = []
    prev = None
    for line, kind in kept:
        if out and out[-1] == line:
            continue
        # 文と公演ブロックは独立させ、休演/出演の行は公演行の直下に置く。
        if prev is not None and (kind != "label" or prev == "sentence"):
            out.append("")
        out.append(line)
        prev = kind
    summary = "\n".join(out).strip()
    return summary or None


def extract_akb_summary(body, category):
    """AKB48月次スケジュール: 挨拶文を除き、公演スケジュールにつきまして…
    の導入文から全公演（休館日含む）。休演情報は absence 形式。"""
    if category != "schedule":
        return extract_akb_absence_summary(body)
    lines = _body_lines(body)
    date_line_re = re.compile(
        r"^(\d{1,2}/\d{1,2}\s*[（(][^）)]*[）)]"
        r"(?:\s*[～〜~]\s*\d{1,2}/\d{1,2}\s*[（(][^）)]*[）)])?)"
        r"\s*(.*)$")
    intro = None
    blocks = []
    current = None
    for line in lines:
        if (current is None and intro is None
                and re.search(r"公演スケジュールにつきまして、.*更新がございますのでお知らせいたします。?$", line)):
            intro = line
            continue
        dm = date_line_re.match(line)
        if dm:
            date = re.sub(r"\s+", "", dm.group(1))
            # 日付行の広い空白は本文で単一空白に潰れているので戻す。
            rest = re.sub(r"\s+(\d{1,2}:\d{2}開演(?:／\d{1,2}:\d{2}開演)?)$",
                          r"    \1", dm.group(2).strip())
            current = [f"{date}    {rest}" if rest else date]
            blocks.append(current)
            continue
        if current is None:
            continue
        if (re.match(r"【(?:配信について|チケット|お申し込み|注意事項)", line)
                or re.match(r"(?:応募|申込)受付のご案内", line)
                or re.match(r"この機会に是非", line)):
            break
        current.append(line)
    if not blocks:
        return None
    text = "\n\n".join("\n".join(b) for b in blocks)
    return f"{intro}\n\n{text}" if intro else text


def extract_ske_summary(body, category):
    """SKE48: 公式本文の形。スケジュールは導入文と日付・公演行・
    メンバー行、休演・メンバー変更は公式本文（お詫びは除く）。"""
    lines = [normalize_ske_line(line) for line in _body_lines(body)]
    if category == "schedule":
        blocks = []
        intro = None
        i = 0
        while i < len(lines):
            line = lines[i]
            if (intro is None and not blocks
                    and re.search(r"公演募集のお知らせとなります。?$", line)):
                intro = line
                i += 1
                continue
            if re.match(r"■\d{1,2}月\d{1,2}日.*公演", line):
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                if re.match(r"メンバー[:：]", nxt):
                    blocks.append(f"{line}\n\n{nxt}")
                    i += 2
                    continue
                blocks.append(line)
            i += 1
        if not blocks:
            return None
        joined = "\n\n\n".join(blocks)
        return f"{intro}\n\n{joined}" if intro else joined
    kept = []
    for line in lines:
        if re.search(r"お詫び|申し訳|何卒ご理解", line):
            break
        if re.match(r"【(?:チケット|応募|注意事項)", line):
            break
        if (not kept and re.search(r"(?:休演|不参加|メンバー変更)", line)
                and "公演" in line):
            kept.append(line)
        elif (re.search(r"(?:それに伴い|下記|以下)", line)
              and re.search(r"(?:変更|出演)", line) and len(line) <= 120):
            kept.append(line)
        elif re.match(r"【(?:休演|出演|不参加)】", line):
            kept.append(line)
        elif re.match(r"■\d{1,2}月\d{1,2}日.*公演", line):
            kept.append(line)
        elif re.match(r"(?:出演メンバー|メンバー|出演)[:：]", line):
            kept.append(line)
    return "\n\n".join(kept) if kept else None


def extract_nmb_member_change_summary(body, title):
    """NMB48メンバー変更: 日付、時刻と演目の公演行、休演の注記行、
    出演メンバー一覧。冒頭の更新通知はそのまま上に置く。"""
    lines = _body_lines(body)
    notices = []
    kept = []  # (line, kind) kind は date / performance / note / members
    for line in lines:
        if re.search(r"申し訳|お詫び|ご理解・ご了承", line):
            break
        if not kept and re.match(r"\[[^\]]*(?:更新|追記)\]", line):
            notices.append(re.sub(r"^(\[[^\]]*(?:更新|追記)\])\s*", r"\1 ", line))
            continue
        if re.fullmatch(
                r"(?:【)?\d{1,2}月\d{1,2}日(?:\s*[（(][^）)]*[）)])?\s*】?",
                line):
            kept.append((line, "date"))
        elif ("開演" in line or "開場" in line) and "公演" in line \
                and re.search(r"\d{1,2}[:：]\d{2}", line):
            kept.append((line, "performance"))
        elif re.match(r"※", line) and re.search(
                r"(?:休演|不参加|出演|変更)", line):
            kept.append((line, "note"))
        elif re.match(r"(?:出演メンバー|出演)[:：]\s*\S", line) \
                or re.match(r"【(?:休演|出演)】", line):
            kept.append((line, "members"))
    if not any(k in ("performance", "note") for _, k in kept):
        return None
    # 日付がタイトルにしかない記事は日付行を補う。
    if not any(k == "date" for _, k in kept):
        dm = re.search(r"(\d{1,2})月(\d{1,2})日", title)
        if dm:
            kept.insert(0, (f"{dm.group(1)}月{dm.group(2)}日", "date"))
    out = []
    prev = None
    for line, kind in kept:
        if out and out[-1] == line:
            continue
        blank_before = prev is not None and (
            kind == "note" or kind == "date"
            or (kind == "members" and prev == "note")
            or (kind == "performance" and prev in ("members", "note"))
        )
        if blank_before:
            out.append("")
        out.append(line)
        prev = kind
    summary = "\n".join(out).strip()
    if not summary:
        return None
    return "\n".join(notices) + "\n\n" + summary if notices else summary


def extract_ngt_summary(body):
    """NGT48月次出演メンバー: 公式本文どおり全文（導入文と日付ブロック
    すべて。挨拶・一般注意とチケット申込の節は除く）。"""
    paragraphs = [p.strip() for p in re.split(r"\n\n+", body) if p.strip()]
    # 特別公演の出演メンバー発表（＜出演メンバー＞形式）は、導入文と
    # メンバー一覧・休養中の注記だけ残し、チケット案内は除く。
    member_para = next((i for i, p in enumerate(paragraphs)
                        if p.startswith("＜出演メンバー＞")), -1)
    if member_para >= 0:
        intro = None
        for paragraph in paragraphs[:member_para]:
            for line in paragraph.split("\n"):
                if re.search(r"についてお知らせいたします。?$", line.strip()):
                    intro = line.strip()
        block = paragraphs[member_para]
        parts = [intro, block] if intro else [block]
        return "\n\n".join(parts)
    first = next((i for i, p in enumerate(paragraphs)
                  if re.match(r"【\d{1,2}/\d{1,2}", p)), -1)
    if first < 0:
        return None
    intro = None
    for paragraph in paragraphs[:first]:
        for line in paragraph.split("\n"):
            if re.search(r"についてお知らせいたします。?$", line.strip()):
                intro = line.strip()
    blocks = []
    for paragraph in paragraphs[first:]:
        if paragraph.startswith("■"):
            break
        blocks.append(paragraph)
    if not blocks:
        return None
    joined = "\n\n".join(blocks)
    return f"{intro}\n\n{joined}" if intro else joined


def extract_hkt_summary(body):
    """HKT48出演メンバー: 導入文と日付ブロックすべてを公式本文どおり。
    日付ブロックがなければ開催案内形式（開催日程の節）を見る。"""
    lines = _body_lines(body)

    def is_block_start(line):
        return bool(re.match(r"●.*\d{1,2}月\d{1,2}日", line))

    first = next((i for i, line in enumerate(lines) if is_block_start(line)), -1)
    if first < 0:
        return extract_hkt_schedule_summary(lines)
    intro = None
    for line in lines[:first]:
        if re.search(r"出演メンバーをお知らせ(?:致します|いたします)。?$", line):
            intro = line
    blocks = []
    current = None
    for line in lines[first:]:
        if is_block_start(line):
            if current:
                blocks.append("\n".join(current))
            # 開場の前の全角スペースは本文で半角に潰れているので戻す。
            current = [re.sub(r"([）)])\s+(開場)", r"\1　\2", line)]
            continue
        if current is None:
            break
        if re.match(r"※開場時間", line) or re.search(
                r"公演チケットのご購入|申込詳細|ご応募は|皆様のご来場", line):
            break
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    if not blocks:
        return None
    joined = "\n\n".join(blocks)
    return f"{intro}\n\n{joined}" if intro else joined


def extract_hkt_schedule_summary(lines):
    """HKT48開催案内: 挨拶文と開催日程の公演行まで。会場・チケット
    情報は除く。同日2公演目は日付なしで字下げして書かれる。"""
    heading = next((i for i, line in enumerate(lines)
                    if re.fullmatch(r"■\s*開催日程\s*", line)), -1)
    if heading < 0:
        return None
    intro = []
    for line in lines[:heading]:
        if re.match(r"開催概要は", line) or line.startswith("■"):
            break
        intro.append(line)
    schedule = []
    for line in lines[heading + 1:]:
        if line.startswith("■") or line.startswith("※") \
                or re.match(r"お問い合わせ", line):
            break
        if "公演" not in line or not re.search(r"\d{1,2}[:：]\d{2}\s*開演", line):
            continue
        dated = re.match(
            r"^(\d{1,2}月\d{1,2}日(?:[（(][^）)]*[）)])?)\s+(.*)$", line)
        if dated:
            # 日付の後の全角スペースは本文で半角に潰れているので戻す。
            schedule.append(f"{dated.group(1)}　{dated.group(2)}")
        else:
            schedule.append(" " * 30 + line)
    if not schedule:
        return None
    return "\n\n".join([*intro, "■開催日程", *schedule])


def extract_stu_summary(body):
    """STU48: SHOWCASE LIVE等は公演タイトル/公演日/会場/開場・開演/
    出演メンバーの節の形、月次スケジュールは導入文と日付ごとの
    公演行・会場行。"""
    lines = _body_lines(body)
    first_title = next((i for i, line in enumerate(lines)
                        if re.match(r"■\s*公演タイトル", line)), -1)
    if first_title >= 0:
        intro = []
        for line in lines[:first_title]:
            if re.fullmatch(r"＜.*＞", line):
                break
            intro.append(line)
            if re.search(r"開催が決定しました[。！]?$", line):
                break
        if not any("開催が決定しました" in line for line in intro):
            # 休演のお知らせは、発表文・休演文・「休演：名前」だけ残し、
            # お詫びと区切り線は除く。
            absence = [line for line in intro
                       if "休演" in line
                       and not re.search(r"お詫び|ご理解|ご了承", line)]
            if absence:
                head = [line for line in absence
                        if not re.match(r"休演[:：]", line)]
                kyuen = [line for line in absence
                         if re.match(r"休演[:：]", line)]
                intro = head + ([""] + kyuen if kyuen else [])
            else:
                intro = []
        keep_labels = {"公演タイトル", "公演日", "開催日", "会場",
                       "開場/開演", "開演時間", "出演メンバー", "出演"}
        blocks = []
        current = None
        keeping = False
        for line in lines[first_title:]:
            label = re.match(r"^■\s*([^:：\s]+)\s*[:：]?\s*(.*)$", line)
            if label:
                name = re.sub(r"\s+", "", label.group(1))
                if name == "公演タイトル":
                    if current:
                        blocks.append("\n".join(current))
                    current = []
                keeping = current is not None and name in keep_labels
                if keeping and current is not None:
                    current.append(f"■{name}")
                    rest = label.group(2).strip()
                    if rest:
                        current.append(rest)
                continue
            if re.fullmatch(r"＜.*＞", line) or re.fullmatch(r"_+", line):
                keeping = False
                continue
            if line.startswith("※"):
                # 「※本公演は◯名での出演となります。」だけ残す。
                if keeping and current is not None and re.match(
                        r"※本公演は\d+名での出演となります。$", line):
                    current.append(line)
                keeping = False
                continue
            if keeping and current is not None:
                current.append(line)
        if current:
            blocks.append("\n".join(current))
        if not blocks:
            return None
        joined = "\n\n".join(blocks)
        return "\n".join(intro) + "\n\n" + joined if intro else joined
    # 月次スケジュール: 導入文と 1/11(月・祝) 形式の日付ブロック。
    paragraphs = [p.strip() for p in re.split(r"\n\n+", body) if p.strip()]
    first = next((i for i, p in enumerate(paragraphs)
                  if re.match(r"\d{1,2}/\d{1,2}\s*[（(]", p)), -1)
    if first < 0:
        return None
    intro = None
    for paragraph in paragraphs[:first]:
        for line in paragraph.split("\n"):
            if re.search(r"公演スケジュールをお知らせ(?:致します|いたします)。?$",
                         line.strip()):
                intro = line.strip()
    blocks = []
    for paragraph in paragraphs[first:]:
        if not re.match(r"\d{1,2}/\d{1,2}\s*[（(]", paragraph):
            break
        # 開演時刻の前の全角スペースは本文で半角に潰れているので戻す。
        blocks.append(re.sub(r"\s+(\d{1,2}:\d{2}開演予定|開演時間調整中)",
                             "　" + r"\1", paragraph))
    if not blocks:
        return None
    joined = "\n\n".join(blocks)
    return f"{intro}\n\n{joined}" if intro else joined


def extract_performance_summary(body, title, category, group):
    """本文整形の入口。グループ別形式を試し、合わなければ公演名・日付・
    開演時刻・出演メンバーの行だけを抜く汎用抽出に落ちる。
    NMB48スケジュールは更新通知で対象公演を絞る。"""
    if group == "AKB48":
        akb = extract_akb_summary(body, category)
        if akb:
            return akb
    if group == "SKE48":
        ske = extract_ske_summary(body, category)
        if ske:
            return ske
    if group == "NGT48":
        ngt = extract_ngt_summary(body)
        if ngt:
            return ngt
    if group == "HKT48":
        hkt = extract_hkt_summary(body)
        if hkt:
            return hkt
    if group == "STU48":
        stu = extract_stu_summary(body)
        if stu:
            return stu
    if group == "NMB48" and category != "schedule":
        nmb = extract_nmb_member_change_summary(body, title)
        if nmb:
            return nmb
    lines = _body_lines(body)

    date_re = re.compile(
        r"(?:\d{4}年)?\d{1,2}月\s*\d{1,2}日|\d{1,2}/\d{1,2}(?:\s*[（(][^）)]*[）)])?")
    performance_re = re.compile(
        r"「[^」]+」\s*(?:公演|クリスマス(?:・イブ)?公演|生誕祭|卒業公演)"
        r"|SHOWCASE LIVE|特別公演|記念公演|卒業公演|生誕祭|演目[:：]")
    date_heading_re = re.compile(
        r"^(?:【|●|■)?\s*(?:(?:\d{4}年)?\d{1,2}月\s*\d{1,2}日"
        r"|\d{1,2}/\d{1,2})(?:\s*[（(][^）)]*[）)])?"
        r"(?:\s*開場\s*\d{1,2}[:：]\d{2}\s*/\s*開演\s*\d{1,2}[:：]\d{2})?\s*】?$")
    label_re = re.compile(
        r"^■\s*(公演タイトル|公演名|公演日|開催日(?!程)|開場\s*/\s*開演|開演時間|出演メンバー|演目)"
        r"\s*[:：]?\s*(.*)$")
    member_label_re = re.compile(r"^(?:出演メンバー|出演|メンバー)[:：]\s*\S")
    irrelevant_section_re = re.compile(
        r"^(?:■|【|◆|★|『)[^】』]*?"
        r"(?:チケット|チケプラ|ROOMS枠|ご案内|注意事項|応募|受付|申込|当落|料金|席種|会場|配信|"
        r"プレゼント|手荷物|車いす|持ち込み|未就学|イベント開催|問い合わせ|アクセス|グッズ|物販|"
        r"キャンペーン|本人確認|ATTENTION|当日券|前売券|先行)", re.I)
    irrelevant_line_re = re.compile(
        r"チケット|申込|受付|応募|当落|入金|トレード|販売|購入|発券|入場|本人確認|グッズ|配信|"
        r"ON DEMAND|キャンペーン|プレゼント|問い合わせ|アクセス|料金|席種|指定席|ドリンク代|前座|"
        r"劇場休館日|払い戻し|変更となる可能性|変更となる場合|お詫び|申し訳|ご了承|ありがとう|"
        r"お願いいたします|お願い致します|皆様のご来場|ご来場お待ち")

    out = []
    last_kind = None

    def push(line, kind, break_before):
        nonlocal last_kind
        if out and out[-1] == line:
            return
        if break_before and out and out[-1] != "":
            out.append("")
        out.append(line)
        last_kind = kind

    # 公演タイトルの節がある本文は、導入文の繰り返しを避けてそこから読む。
    has_title_label = any(re.match(r"■\s*公演タイトル", line) for line in lines)
    seen_title_label = False
    suppress = False
    pending_label = None

    for line in lines:
        if "前座" in line:
            continue
        if re.fullmatch(r"■\s*(?:公演概要|開催日程|公演日程|開催概要)\s*", line):
            suppress = False
            pending_label = None
            continue
        label = label_re.match(line)
        if label:
            seen_title_label = True
            suppress = False
            if label.group(1) == "公演タイトル":
                name = "公演名"
            elif label.group(1) in ("公演日", "開催日"):
                name = "日付"
            else:
                name = re.sub(r"\s+", "", label.group(1))
            rest = label.group(2).strip()
            if rest:
                push(f"{name}：{rest}",
                     "members" if name == "出演メンバー" else "performance", False)
                pending_label = None
            else:
                pending_label = name
            continue
        if has_title_label and not seen_title_label:
            continue
        if pending_label:
            if irrelevant_section_re.search(line):
                pending_label = None
                # 通常処理へ落とす
            else:
                push(f"{pending_label}：{line}",
                     "members" if pending_label == "出演メンバー" else "performance",
                     False)
                pending_label = None
                continue

        # 出演メンバー一覧と休演・代役の行は常に対象。節の抑制も解除する。
        if member_label_re.search(line) and not re.search(r"変更|可能性|場合", line):
            suppress = False
            push(line, "members", False)
            continue
        if re.match(r"【(?:出演|休演)】", line):
            suppress = False
            push(line, "members", False)
            continue
        if (last_kind is not None
                and re.search(r"(?:出演メンバー|メンバー)[^。]*(?:改めてお知らせ|後日[^。]*お知らせ|決定次第|決まり次第|未定)", line)):
            suppress = False
            # メンバー未発表の注記は公式本文の形（※付き、公演行の
            # 直後・空行なし）のまま出す。
            if re.match(r"※\s*出演メンバーは決まり次第", line):
                push(line, "note", False)
            else:
                push(re.sub(r"^※\s*", "", line), "note", True)
            continue
        if ((re.search(r"(?:休演|不参加)", line)
             and (performance_re.search(line) or date_re.search(line)
                  or "出演" in line)
             and not re.search(r"前座|場合|払い戻し", line))
                or re.search(r"(?:出演いたします|出演します)", line)):
            suppress = False
            push(re.sub(r"^※\s*", "", line), "note", False)
            continue
        if irrelevant_section_re.search(line) \
                or re.match(r"お問い合わせ先", line) \
                or re.search(r"キャンペーン.*開催中", line):
            suppress = True
            continue
        if suppress:
            continue
        if irrelevant_line_re.search(line):
            continue
        if re.match(r"https?://", line) or re.search(r"https?://", line):
            continue
        if re.fullmatch(r"\[[^\]]+\]", line) \
                or re.search(r"｜.*\.(?:jp|com|net)\b", line):
            continue
        if re.match(r"会場[・:：]", line):
            continue
        if re.search(r"お知らせ(?:いたします|致します|します)", line):
            continue
        if re.search(r"開催(?:が決定|すること|いたします)", line) \
                and not performance_re.search(line):
            continue
        if date_heading_re.search(line):
            push(re.sub(r"^●\s*", "", line), "date", True)
            continue
        is_performance = bool(performance_re.search(line))
        is_time = ("開演" in line or "開場" in line) \
            and bool(re.search(r"\d{1,2}[:：;]\d{2}", line))
        if is_performance or is_time:
            break_before = last_kind is not None and last_kind != "date" \
                and bool(re.match(r"(?:■|●|＜)", line))
            push(re.sub(r"^●\s*", "", line),
                 "performance" if is_performance else "time", break_before)
            continue
        # 公演・時刻行の直後のラベルなしメンバー名一覧。
        if (last_kind in ("performance", "time", "date")
                and re.fullmatch(r"[一-龯ぁ-んァ-ヶー・、\s]+", line)
                and len(re.findall(r"[・、]", line)) >= 2
                and len(line) <= 300):
            push(line, "members", False)
            continue

    # 孤立した日付見出し（休館日など）は落とす。
    paragraphs = []
    for p in re.split(r"\n\n", "\n".join(out)):
        p = p.strip()
        if not p:
            continue
        ls = p.split("\n")
        if len(ls) == 1 and date_heading_re.search(ls[0]):
            continue
        paragraphs.append(p)
    summary = "\n\n".join(paragraphs).strip()
    if not summary:
        return None
    # 日付がタイトルにしかない記事は日付見出しを補う。
    if not date_re.search(summary):
        title_dates = list(re.finditer(r"(\d{1,2})月(\d{1,2})日", title))
        if title_dates:
            first, last = title_dates[0], title_dates[-1]
            if len(title_dates) == 1:
                heading = f"{first.group(1)}月{first.group(2)}日"
            else:
                heading = (f"{first.group(1)}月{first.group(2)}日"
                           f"～{last.group(1)}月{last.group(2)}日")
            summary = f"{heading}\n{summary}"
    # NMB48スケジュール記事は冒頭の更新通知で対象公演を絞る。
    if group == "NMB48":
        return filter_nmb_updated_performances(body, title, summary)
    return summary


# ---------- NMB48 更新スナップショット / 休演更新の重複判定 ----------
# NMB48のアメブロスケジュール記事は同じURLのまま更新され、冒頭に
# [○日○時更新] や [○日○時追記] の通知が付く。通知が変わるたびに新しい発表として
# 積み上げ、古い版も残す（id は url + update_key）。
# ただしスケジュール記事の休演更新で、別に出演メンバー変更記事が
# ある場合は新規作成しない（その別記事が発表本体）。

def nmb_update_key(body):
    """NMB48記事の版の同一性: 冒頭の更新通知行（正規化済み）。
    通知がなければ空文字。"""
    top_lines = [line.strip() for line in body.split("\n") if line.strip()][:8]
    notices = []
    for line in top_lines:
        if re.match(r"\[[^\]]*(?:更新|追記)\]", line):
            notices.append(re.sub(r"^(\[[^\]]*(?:更新|追記)\])\s*", r"\1 ", line))
        elif notices or "ATTENTION" in line:
            break
    return "\n".join(notices)


def nmb_notice_is_relevant(notice_text):
    """更新通知がメンバー/公演の変更を伝えるものか（チケット販売のみの
    更新は新しい発表にしない）。"""
    member_update = bool(
        re.search(r"(?:出演メンバー|メンバー)[^。]*(?:追記|変更|更新)", notice_text)
        or re.search(r"(?:追記|変更|更新)[^。]*(?:出演メンバー|メンバー)", notice_text))
    performance_update = bool(
        re.search(r"公演[^。]*(?:開演時間|時刻|演目|日程|中止|延期|追加|変更)", notice_text)
        and not re.search(r"先着|チケット|受付|販売|申込", notice_text))
    return member_update or performance_update


def nmb_absent_names_by_date(body):
    """休演の注記行から、公演日ごとの休演メンバー名。"""
    by_date = {}
    current = ""
    for raw_line in body.split("\n"):
        line = raw_line.strip()
        heading = re.match(
            r"^(?:■\s*)?(\d{1,2})月(\d{1,2})日(?:\s*[（(][^）)]*[）)])?\s*$",
            line)
        if heading:
            current = f"{int(heading.group(1))}-{int(heading.group(2))}"
            continue
        if not current or not line.startswith("※") or "休演" not in line:
            continue
        m = re.match(r"^※\s*([^\s。]+?)が[^。]*休演", line)
        if not m:
            continue
        names = [n.strip() for n in re.split(r"[、・]", m.group(1))]
        names = [n for n in names if 0 < len(n) <= 12]
        if names:
            by_date[current] = by_date.get(current, []) + names
    return by_date


def _nmb_title_dates(title):
    return [(int(m.group(1)), int(m.group(2)))
            for m in re.finditer(r"(\d{1,2})月(\d{1,2})日", title)]


def _nmb_infer_month(title_dates, day):
    if not title_dates:
        return 0
    first, last = title_dates[0], title_dates[-1]
    if last[0] != first[0] and day <= last[1] and day < first[1]:
        return last[0]
    return first[0]


def _nmb_notice_dates(notice, title_dates):
    """更新通知が名指しする公演日の (month, day) 一覧。"""
    dates = []
    range_m = re.search(
        r"(?:(\d{1,2})月)?(\d{1,2})日\s*[～〜~-]\s*(?:(\d{1,2})月)?(\d{1,2})日",
        notice)
    if range_m:
        start_day, end_day = int(range_m.group(2)), int(range_m.group(4))
        start_month = int(range_m.group(1)) if range_m.group(1) \
            else _nmb_infer_month(title_dates, start_day)
        end_month = int(range_m.group(3)) if range_m.group(3) \
            else _nmb_infer_month(title_dates, end_day)
        if start_month == end_month:
            dates = [(start_month, d) for d in range(start_day, end_day + 1)
                     if d - start_day <= 31]
        else:
            dates = ([(start_month, d) for d in range(start_day, 32)]
                     + [(end_month, d) for d in range(1, end_day + 1)])
        return dates
    last_month = 0
    for m in re.finditer(r"(?:(\d{1,2})月)?(\d{1,2})日", notice):
        day = int(m.group(2))
        month = int(m.group(1)) if m.group(1) \
            else (last_month or _nmb_infer_month(title_dates, day))
        last_month = month
        dates.append((month, day))
    return dates


def nmb_absence_update_targets(title, body):
    """スケジュール記事の更新通知が伝える休演公演の一覧。
    休演更新でない（メンバー追記・チケット案内・休演を伴わない
    メンバー変更・それらとの混在）場合は None で、その更新は
    自分の発表として残る。"""
    notices = [re.sub(r"^\[[^\]]*(?:更新|追記)\]\s*", "", line)
               for line in nmb_update_key(body).split("\n") if line]
    if not notices:
        return None
    title_dates = _nmb_title_dates(title)
    absent_by_date = nmb_absent_names_by_date(body)
    targets = {}
    relevant = 0
    for notice in notices:
        if not nmb_notice_is_relevant(notice):
            continue
        relevant += 1
        absence_notice = "休演" in notice
        change_notice = bool(
            re.search(r"(?:出演メンバー|メンバー)[^。]*変更", notice)
            or "メンバー変更" in notice)
        if not absence_notice and not change_notice:
            return None
        dates = _nmb_notice_dates(notice, title_dates)
        if not dates:
            return None
        for month, day in dates:
            absent_names = absent_by_date.get(f"{month}-{day}", [])
            if not absence_notice and not absent_names:
                return None
            key = f"{month}-{day}"
            if key in targets:
                merged = list(dict.fromkeys(
                    targets[key]["absent_names"] + absent_names))
                targets[key]["absent_names"] = merged
            else:
                targets[key] = {"month": month, "day": day,
                                "absent_names": absent_names}
    if relevant == 0 or not targets:
        return None
    return list(targets.values())


def _nmb_candidate_covers_absence(candidate, target, schedule_url, schedule_when):
    """別のメンバー変更記事が休演公演1件を覆うか。"""
    if candidate["url"] == schedule_url:
        return False
    if candidate["category"] not in ("members", "absence"):
        return False
    if not re.search(r"出演メンバー変更|メンバー変更|休演", candidate["title"]):
        return False
    date = re.search(r"(\d{1,2})月(\d{1,2})日", candidate["title"])
    if not date and candidate["body"]:
        date = re.search(
            r"(?:^|\n)\s*(?:■\s*)?(\d{1,2})月(\d{1,2})日"
            r"(?:\s*[（(][^）)]*[）)])?\s*(?:\n|$)",
            candidate["body"])
    if not date:
        return False
    if int(date.group(1)) != target["month"] or int(date.group(2)) != target["day"]:
        return False
    # 同じ月日でも年が違えば別の公演。
    if schedule_when and candidate["when"] and abs(
            (candidate["when"] - schedule_when).total_seconds()) > 60 * 86400:
        return False
    if target["absent_names"] and candidate["body"]:
        return ("休演" in candidate["body"]
                and any(name in candidate["body"]
                        for name in target["absent_names"]))
    return True


def is_covered_nmb_absence_update(title, body, url, when, candidates):
    """スケジュール記事の更新が休演更新で、別のメンバー変更記事が
    その休演公演すべてを覆っているか。"""
    targets = nmb_absence_update_targets(title, body)
    if not targets:
        return False
    return all(
        any(_nmb_candidate_covers_absence(c, target, url, when)
            for c in candidates)
        for target in targets
    )


def format_nmb_body_text(text):
    """NMB48の要約を記事本文の形に整える: 日付見出しの下、2公演目以降の
    前に空行。昼夜2公演の出演メンバーが同じ場合は公演行を並べ、空行を
    置いてメンバー一覧を1回だけ出す。"""
    def is_show_line(line):
        return bool(re.match(r"・\s*\d{1,2}[:：]\d{2}", line))

    def is_date_heading(line):
        return bool(re.fullmatch(
            r"(?:■\s*)?\d{1,2}月\d{1,2}日(?:\s*[（(][^）)]*[）)])?\s*",
            line))

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if not any(is_show_line(line) for line in lines):
        return text
    blocks = []
    block = {"heading": [], "segments": []}
    blocks.append(block)
    for line in lines:
        if is_date_heading(line) and (block["heading"] or block["segments"]):
            block = {"heading": [line], "segments": []}
            blocks.append(block)
        elif is_show_line(line):
            block["segments"].append({"show": line, "body": []})
        elif block["segments"]:
            block["segments"][-1]["body"].append(line)
        else:
            block["heading"].append(line)
    rendered = []
    for block in blocks:
        heading, segments = block["heading"], block["segments"]
        if not heading and not segments:
            continue
        groups = []
        for segment in segments:
            last = groups[-1] if groups else None
            same_body = bool(
                last and last["body"] and last["body"] == segment["body"])
            listed_once = bool(
                last and not last["body"]
                and any(re.match(r"(?:出演[:：]|※\s*出演メンバーは決まり次第)",
                                 line)
                        for line in segment["body"]))
            if last and (same_body or listed_once):
                last["shows"].append(segment["show"])
                if segment["body"]:
                    last["body"] = segment["body"]
            else:
                groups.append({"shows": [segment["show"]],
                               "body": segment["body"]})
        out = list(heading)
        for i, group in enumerate(groups):
            if i > 0:
                out.append("")
            out.extend(group["shows"])
            if group["body"]:
                # メンバー未発表の注記だけの場合は公演行の直後に置く
                # （メンバー一覧のときだけ空行を置く）。
                note_only = all(
                    re.match(r"※\s*出演メンバーは決まり次第", line)
                    for line in group["body"])
                if len(group["shows"]) > 1 and not note_only:
                    out.append("")
                out.extend(group["body"])
        rendered.append("\n".join(out))
    return "\n\n".join(rendered)


def filter_nmb_updated_performances(body, title, summary):
    """NMB48スケジュール記事の要約を、冒頭の更新通知が名指しする公演
    だけに絞る。結果は記事本文の形: 更新通知行、空行、変更された公演。
    更新通知がなければ全公演分（初回）。チケット販売のみの更新は
    公演の変更がないので None（新しい発表にしない）。"""
    top_lines = [line.strip() for line in body.split("\n") if line.strip()][:8]
    notices = []  # (text, line) text は解析用、line は表示用そのまま
    for line in top_lines:
        bracket = re.match(r"^\[[^\]]*(?:更新|追記)\]\s*(.*)$", line)
        if bracket:
            notices.append((bracket.group(1),
                            re.sub(r"^(\[[^\]]*(?:更新|追記)\])\s*", r"\1 ", line)))
        elif (not notices and len(line) <= 120 and ("更新" in line or "追記" in line)
              and re.search(r"(?:メンバー|公演)", line)
              and re.search(r"\d{1,2}日", line)):
            notices.append((line, line))
        elif notices or "ATTENTION" in line:
            break
    if not notices:
        return format_nmb_body_text(summary)
    title_dates = _nmb_title_dates(title)
    targets = []
    relevant_lines = []
    relevant = 0
    for notice, notice_line in notices:
        if not nmb_notice_is_relevant(notice):
            continue
        relevant += 1
        relevant_lines.append(notice_line)
        stage_m = re.search(r"「([^」]+)」", notice)
        stage = stage_m.group(1) if stage_m else None
        time_m = re.search(r"(\d{1,2})[:：](\d{2})", notice)
        show_time = f"{int(time_m.group(1))}:{time_m.group(2)}" if time_m else None
        part = "昼" if "昼公演" in notice else ("夜" if "夜公演" in notice else None)
        for month, day in _nmb_notice_dates(notice, title_dates):
            targets.append({"month": month, "day": day, "time": show_time,
                            "stage": stage, "part": part})
    if relevant == 0:
        return None
    if not targets:
        return "\n".join(relevant_lines) + "\n\n" + format_nmb_body_text(summary)
    kept = []
    for paragraph in summary.split("\n\n"):
        lines = paragraph.split("\n")
        para_month = para_day = 0
        for line in lines[:2]:
            dm = re.search(r"(?:(\d{1,2})月)?(\d{1,2})日", line)
            if dm:
                para_day = int(dm.group(2))
                para_month = int(dm.group(1)) if dm.group(1) \
                    else _nmb_infer_month(title_dates, para_day)
                break
        matching = [t for t in targets
                    if t["day"] == para_day
                    and (t["month"] == 0 or t["month"] == para_month)]
        if not matching:
            continue
        if all(not t["time"] and not t["stage"] and not t["part"]
               for t in matching):
            kept.append(paragraph)
            continue
        # 通知が名指しする公演だけに絞る。
        heading = []
        segments = []
        for line in lines:
            if ("開演" in line or "開場" in line) \
                    and ("公演" in line or "「" in line):
                segments.append([line])
            elif segments:
                segments[-1].append(line)
            else:
                heading.append(line)

        def segment_matches(segment):
            head = segment[0] if segment else ""
            for t in matching:
                if t["stage"] and t["stage"] not in head:
                    continue
                if t["time"]:
                    tm = re.search(r"(\d{1,2})[:：;](\d{2})", head)
                    if not tm or f"{int(tm.group(1))}:{tm.group(2)}" != t["time"]:
                        continue
                if t["part"]:
                    if f"{t['part']}公演" in head:
                        return True
                    tm = re.search(r"(\d{1,2})[:：;]\d{2}", head)
                    if not tm:
                        continue
                    hour = int(tm.group(1))
                    if (hour < 16) == (t["part"] == "昼"):
                        return True
                    continue
                return True
            return False

        kept_segments = [s for s in segments if segment_matches(s)]
        if kept_segments:
            kept.append("\n".join(heading + [line for s in kept_segments
                                             for line in s]))
        else:
            kept.append(paragraph)
    if not kept:
        return None
    return ("\n".join(relevant_lines) + "\n\n"
            + format_nmb_body_text("\n\n".join(kept)))


# ---------- 日時 ----------

def jst_noon(year, month, day):
    """日付のみの発表を日本時間の正午に置く（日付の区切りを安定させる）。"""
    return datetime(year, month, day, 12, 0, tzinfo=JST)


def jst_datetime(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=JST)


def same_jst_day(a, b):
    return a.astimezone(JST).date() == b.astimezone(JST).date()


def iso_utc(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


# ---------- 取得元 ----------
# 候補は dict: group / category / title / url / source_label /
# published_at (datetime か None) / published_has_time / body_raw /
# list_date (一覧で見えた日付。NGT48の更新判定用)。
# body_raw が None の候補は、既存の本文をそのまま保持する
# （新規・更新分だけ本文を取得するため）。

def to_candidates(group, source_label, raw_items):
    seen = set()
    candidates = []
    for raw in raw_items:
        title, url = raw["title"], raw["url"]
        if not title or not url or url in seen or url in EXCLUDED_URLS:
            continue
        seen.add(url)
        category = classify(title, group)
        if not category:
            continue
        candidates.append({
            "group": group,
            "category": category,
            "title": title,
            "url": url,
            "source_label": source_label,
            "published_at": raw.get("published_at"),
            "published_has_time": raw.get("published_has_time", False),
            "body_raw": raw.get("body_raw"),
            "list_date": raw.get("list_date"),
        })
    return candidates


def fetch_ameblo(group, blog):
    """アメブロ公式ブログのRSS。description に本文HTMLが入っているので
    詳細ページの取得は不要。発表日時は RSS の pubDate。"""
    xml = fetch_text(f"https://ameblo.jp/{blog}/rss20.xml")
    raw_items = []
    for block in re.findall(r"<item>[\s\S]*?</item>", xml):
        title_m = re.search(r"<title>([\s\S]*?)</title>", block)
        link_m = re.search(r"<link>([\s\S]*?)</link>", block)
        pub_m = re.search(r"<pubDate>([\s\S]*?)</pubDate>", block)
        desc_m = re.search(r"<description>([\s\S]*?)</description>", block)
        title = clean_text(title_m.group(1)) if title_m else ""
        url = decode_entities(link_m.group(1).strip()) if link_m else ""
        published_at = None
        if pub_m:
            try:
                published_at = parsedate_to_datetime(pub_m.group(1).strip())
            except (ValueError, TypeError):
                published_at = None
        body_raw = None
        if desc_m and desc_m.group(1).strip():
            description = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1",
                                 desc_m.group(1))
            body_raw = clean_body_text(html_to_body_text(description), title)
        raw_items.append({
            "title": title,
            "url": url,
            "published_at": published_at,
            "published_has_time": published_at is not None,
            "body_raw": body_raw,
        })
    if not raw_items:
        raise ValueError(f"{group}のアメブロRSSを読み取れませんでした")
    return to_candidates(group, f"{group}公式ブログ（アメブロ）", raw_items)


def anchor_items(html, pattern, base):
    out = []
    for m in re.finditer(pattern, html):
        href, inner = m.group(1), m.group(2)
        out.append({
            "title": clean_text(inner),
            "url": href if href.startswith("http") else base + href,
        })
    return out


def _fetch_detail_body(candidate):
    """詳細ページから本文を取る。失敗したら None（次回に回す）。"""
    try:
        html = fetch_text(candidate["url"])
    except Exception as exc:
        log(f"  詳細取得失敗 {candidate['url']}: {exc}")
        return None
    return extract_body(html, candidate["group"], candidate["title"])


def fetch_ske(existing_by_url):
    """SKE48公式サイトのニュース一覧のみ（スケジュール表示からは
    取得しない）。発表は日付のみで時刻は公開されていない。"""
    htmls = []
    last_error = None
    for url in ["https://ske48.co.jp/news/29/",
                "https://ske48.co.jp/news/29/?page=2"]:
        try:
            htmls.append(fetch_text(url))
        except Exception as exc:
            last_error = exc
    if not htmls:
        raise last_error or ValueError("SKE48公式サイトのニュースを読み取れませんでした")
    raw_items = []
    for html in htmls:
        for item in anchor_items(
                html, r'href="([^"]*news/detail/\d+)"[^>]*>([\s\S]*?)</a>',
                "https://ske48.co.jp"):
            title = item["title"]
            # ニュース一覧のアンカーは「カテゴリ YYYY.MM.DD NEW タイトル」形式。
            nm = re.match(
                r"^\S+\s+(\d{4})[./-](\d{1,2})[./-](\d{1,2})\s+(?:NEW\s+)?([\s\S]+)$",
                title)
            if nm:
                raw_items.append({
                    "title": nm.group(4).strip(),
                    "url": item["url"],
                    "published_at": jst_noon(int(nm.group(1)), int(nm.group(2)),
                                             int(nm.group(3))),
                })
                continue
            dm = re.match(r"^(\d{4})[./-](\d{1,2})[./-](\d{1,2})\s+", title)
            published_at = None
            if dm:
                published_at = jst_noon(int(dm.group(1)), int(dm.group(2)),
                                        int(dm.group(3)))
                title = title[dm.end():]
            title = re.sub(r"^NEW\s+", "", title)
            raw_items.append({"title": title, "url": item["url"],
                              "published_at": published_at})
    if not raw_items:
        raise ValueError("SKE48公式サイトのニュースを読み取れませんでした")
    candidates = to_candidates("SKE48", "SKE48公式サイト", raw_items)
    for candidate in candidates:
        existing = existing_by_url.get(candidate["url"])
        if existing is None or not existing.get("body"):
            try:
                html = fetch_text(candidate["url"])
            except Exception as exc:
                log(f"  詳細取得失敗 {candidate['url']}: {exc}")
                continue
            candidate["body_raw"] = extract_body(
                html, "SKE48", candidate["title"])
            if candidate["published_at"] is None:
                # 一覧に日付がなかった場合は詳細ページの日付を使う。
                dm = re.search(
                    r'class="date[^"]*"[^>]*>\s*(\d{4})\.(\d{1,2})\.(\d{1,2})',
                    html)
                if dm:
                    candidate["published_at"] = jst_noon(
                        int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
    return candidates


def fetch_ngt(existing_by_url):
    """NGT48公式（boosty）の一覧と詳細。詳細ページに発表日時がある。"""
    htmls = []
    last_error = None
    for url in ["https://ngt48.boosty.app/", "https://ngt48.boosty.app/feeds"]:
        try:
            htmls.append(fetch_ngt_text(url))
        except Exception as exc:
            last_error = exc
    if not htmls:
        raise last_error or ValueError("NGT48公式（boosty）を読み取れませんでした")
    raw_items = []
    now = datetime.now(UTC)
    for html in htmls:
        # フィードカード: 日付の span と本文段落の1行目がタイトル。
        for m in re.finditer(
                r'href="/feeds/(\d+)"[\s\S]*?<span>(?:(\d{1,2})月(\d{1,2})日|[^<]*)</span>'
                r'[\s\S]*?<p class="text-base[^"]*">\s*([^<\n]+)', html):
            list_date = None
            if m.group(2) and m.group(3):
                month, day = int(m.group(2)), int(m.group(3))
                year = now.astimezone(JST).year
                if jst_noon(year, month, day) > now + timedelta(days=30):
                    year -= 1
                list_date = jst_noon(year, month, day)
            raw_items.append({
                "title": clean_text(m.group(4)),
                "url": f"https://ngt48.boosty.app/feeds/{m.group(1)}",
                "published_at": list_date,
                "list_date": list_date,
            })
        # トップページのアンカーは末尾に UPDATE YYYY.MM.DD が付く。
        for item in anchor_items(
                html, r'href="([^"]*feeds/\d+)"[^>]*>([\s\S]*?)</a>',
                "https://ngt48.boosty.app"):
            title = item["title"]
            dm = re.search(r"(?:UPDATE|PICK UP)?\s*(\d{4})\.(\d{1,2})\.(\d{1,2})\s*$",
                           title)
            if not dm or len(title) > 200:
                continue
            title = title[:dm.start()].strip()
            title = re.sub(r"\s*(UPDATE|PICK UP)\s*$", "", title).strip()
            list_date = jst_noon(int(dm.group(1)), int(dm.group(2)),
                                 int(dm.group(3)))
            raw_items.append({
                "title": title,
                "url": item["url"],
                "published_at": list_date,
                "list_date": list_date,
            })
    if not raw_items:
        raise ValueError("NGT48公式（boosty）の発表を読み取れませんでした")
    # 同じURLがカードとアンカーの両方に出たら、日付のある方を残す。
    by_url = {}
    for raw in raw_items:
        current = by_url.get(raw["url"])
        if current is None or (current["list_date"] is None
                               and raw["list_date"] is not None):
            by_url[raw["url"]] = raw
    candidates = to_candidates("NGT48", "NGT48公式（boosty）",
                               list(by_url.values()))
    for candidate in candidates:
        existing = existing_by_url.get(candidate["url"])
        existing_published = parse_iso(existing.get("publishedAt")) \
            if existing else None
        # 新規・本文なし・一覧の日付が既存の発表日より新しい（更新）場合だけ
        # 詳細ページを取得する。
        needs_detail = (
            existing is None
            or not existing.get("body")
            or (candidate["list_date"] is not None
                and existing_published is not None
                and candidate["list_date"].astimezone(JST).date()
                > existing_published.astimezone(JST).date()))
        if not needs_detail:
            continue
        try:
            html = fetch_ngt_text(candidate["url"])
        except Exception as exc:
            log(f"  詳細取得失敗 {candidate['url']}: {exc}")
            continue
        candidate["body_raw"] = extract_body(html, "NGT48", candidate["title"])
        dm = re.search(
            r'<p class="text-xs text-gray-500[^"]*">\s*'
            r"(\d{4})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})", html)
        if dm:
            candidate["published_at"] = jst_datetime(
                int(dm.group(1)), int(dm.group(2)), int(dm.group(3)),
                int(dm.group(4)), int(dm.group(5)))
            candidate["published_has_time"] = True
    return candidates


def fetch_stu(existing_by_url):
    """STU48公式サイトのニュース一覧。発表は日付のみ。
    一番最初の発表が数ページ後ろにあることがあるので3ページ読む。"""
    htmls = []
    last_error = None
    for page in (1, 2, 3):
        try:
            htmls.append(fetch_text(f"https://sp.stu48.com/news/?page={page}"))
        except Exception as exc:
            last_error = exc
    if not htmls:
        raise last_error or ValueError("STU48公式サイトのニュースを読み取れませんでした")
    raw_items = []
    for html in htmls:
        for item in anchor_items(
                html, r'href="([^"]*news/detail/\d+)"[^>]*>([\s\S]*?)</a>',
                "https://sp.stu48.com"):
            title = item["title"]
            dm = re.match(r"^(?:\S+\s+)?(\d{4})\.(\d{1,2})\.(\d{1,2})\s+", title)
            published_at = None
            if dm:
                published_at = jst_noon(int(dm.group(1)), int(dm.group(2)),
                                        int(dm.group(3)))
                title = title[dm.end():]
            raw_items.append({"title": title, "url": item["url"],
                              "published_at": published_at})
    if not raw_items:
        raise ValueError("STU48公式サイトのニュースを読み取れませんでした")
    candidates = to_candidates("STU48", "STU48公式サイト", raw_items)
    for candidate in candidates:
        existing = existing_by_url.get(candidate["url"])
        if existing is None or not existing.get("body"):
            candidate["body_raw"] = _fetch_detail_body(candidate)
    return candidates


def fetch_group(group, existing_by_url):
    if group == "AKB48":
        return fetch_ameblo("AKB48", "akihabara48")
    if group == "SKE48":
        return fetch_ske(existing_by_url)
    if group == "NMB48":
        return fetch_ameblo("NMB48", "nmb48")
    if group == "HKT48":
        return fetch_ameblo("HKT48", "hkt48")
    if group == "NGT48":
        return fetch_ngt(existing_by_url)
    if group == "STU48":
        return fetch_stu(existing_by_url)
    raise ValueError(group)


# ---------- 統合 ----------

def item_id(group, url, update_key=""):
    """安定した文字列キー。NMB48の更新版は url + update_key のハッシュ。"""
    if update_key:
        digest = hashlib.sha1(update_key.encode("utf-8")).hexdigest()[:12]
        return f"{group}:{url}#{digest}"
    return f"{group}:{url}"


def format_body(candidate, first_time=False):
    """候補の生本文を指定形式に整形する。整形できなければ生本文をそのまま
    （公式URLは含めない）。生本文がなければ None。
    NMB48スケジュール記事の更新で公演の変更がない場合は None
    （新しい発表にしない）。ただし初回は全公演分を出す。"""
    body_raw = candidate["body_raw"]
    if not body_raw:
        return None
    summary = extract_performance_summary(
        body_raw, candidate["title"], candidate["category"], candidate["group"])
    if summary:
        return summary
    if candidate["group"] == "NMB48" and candidate["category"] == "schedule":
        if not first_time:
            return None
        # 初回は更新通知を除いて全公演分を出す。
        without_notices = "\n".join(
            line for line in body_raw.split("\n")
            if not re.match(r"^\[[^\]]*(?:更新|追記)\]", line.strip()))
        summary = extract_performance_summary(
            without_notices, candidate["title"], candidate["category"],
            candidate["group"])
        return summary or body_raw
    return body_raw


def new_item(candidate, now, update_key="", first_time=False):
    """候補から新規itemを作る。SKE48/STU48は日付のみの発表なので、
    発表日が検知当日（日本時間）の場合は検知時刻を入れて
    publishedTimeDetected を立てる（publishedHasTime は false のまま）。
    発表日が当日でないものに検知時刻は入れない。"""
    published_at = candidate["published_at"]
    has_time = candidate["published_has_time"]
    detected = False
    if published_at is None:
        published_at = now
        detected = True
    elif (candidate["group"] in ("SKE48", "STU48") and not has_time
          and same_jst_day(published_at, now)):
        published_at = now
        detected = True
    return {
        "id": item_id(candidate["group"], candidate["url"], update_key),
        "group": candidate["group"],
        "category": candidate["category"],
        "title": candidate["title"],
        "url": candidate["url"],
        "publishedAt": iso_utc(published_at),
        "publishedHasTime": bool(has_time),
        "publishedTimeDetected": bool(detected),
        "sourceLabel": candidate["source_label"],
        "body": format_body(candidate, first_time=first_time) or "",
    }


def update_item(existing, candidate):
    """既存itemを候補で更新する（新しい dict を返す）。
    時刻のある既存の発表日時を、日付のみの値で上書きしない。"""
    item = dict(existing)
    item["category"] = candidate["category"]
    item["title"] = candidate["title"]
    item["sourceLabel"] = candidate["source_label"]
    body = format_body(candidate)
    if body:
        item["body"] = body
    if candidate["published_at"] is not None:
        keep_stored_time = bool(
            existing.get("publishedHasTime")
            or existing.get("publishedTimeDetected")) \
            and not candidate["published_has_time"]
        if not keep_stored_time:
            item["publishedAt"] = iso_utc(candidate["published_at"])
            item["publishedHasTime"] = bool(candidate["published_has_time"])
            if candidate["published_has_time"]:
                item["publishedTimeDetected"] = False
    return item


def _same_announcement_key(item):
    """別URLで同じ発表が再掲された場合の同一性。グループ・種類・
    タイトル・発表日時・本文がすべて同じものだけを重複とみなす
    （本文が違う更新版は重複にしない）。"""
    if not item.get("body"):
        return None
    return (item["group"], item["category"], item["title"],
            item.get("publishedAt") or "", item["body"])


def _url_order(url):
    """重複が複数ある場合に残す順序。URL末尾の数字が小さい
    （先に投稿された）ものを残す。"""
    m = re.search(r"(\d+)(?:\.html)?/?$", url)
    return (int(m.group(1)) if m else 0, url)


def _dedupe_existing(items):
    """既に入ってしまった別URLの重複発表を取り除く。"""
    by_key = {}
    for item in items.values():
        key = _same_announcement_key(item)
        if key is None:
            continue
        by_key.setdefault(key, []).append(item)
    for duplicates in by_key.values():
        if len({i["url"] for i in duplicates}) < 2:
            continue
        keep = min(duplicates, key=lambda i: _url_order(i["url"]))
        for item in duplicates:
            if item["id"] != keep["id"]:
                del items[item["id"]]
    return items


def _is_duplicate_of_existing(items, item):
    """item が、別URLの既存発表と同一内容か。"""
    key = _same_announcement_key(item)
    if key is None:
        return False
    return any(
        existing["url"] != item["url"]
        and _same_announcement_key(existing) == key
        for existing in items.values())


def merge(existing_items, candidates_by_group, now):
    """既存itemsに候補を統合する。(items, new_items) を返す。
    既存は全置換せず、新規・更新分だけを反映する。"""
    items = _dedupe_existing(
        {item["id"]: dict(item) for item in existing_items
         if item["url"] not in EXCLUDED_URLS})
    new_items = []

    # STU48: 同じ公演の発表は一番最初のものだけ残す。候補と、候補にない
    # 既存分を合わせて判定し、重複する候補は追加せず、既存の重複は消す。
    stu_drop_urls = set()
    if "STU48" in candidates_by_group:
        stu_candidates = candidates_by_group["STU48"]
        fetched_urls = {c["url"] for c in stu_candidates}
        dedupe_candidates = []
        for c in stu_candidates:
            existing = next(
                (i for i in items.values() if i["url"] == c["url"]), None)
            body = c["body_raw"] or (existing.get("body") if existing else None)
            entry = stu_dedupe_entry(c["title"], c["category"], body,
                                     c["published_at"])
            if entry and entry[1]:
                dedupe_candidates.append({
                    "url": c["url"], "published_at": c["published_at"],
                    "keys": entry[1]})
        for item in list(items.values()):
            if item["group"] != "STU48" or item["url"] in fetched_urls:
                continue
            entry = stu_dedupe_entry(item["title"], item["category"],
                                     item.get("body"),
                                     parse_iso(item.get("publishedAt")))
            if entry and entry[1]:
                dedupe_candidates.append({
                    "url": item["url"],
                    "published_at": parse_iso(item.get("publishedAt")),
                    "keys": entry[1]})
        stu_drop_urls = stu_duplicate_urls(dedupe_candidates)
        for item_id_key in [k for k, i in items.items()
                            if i["group"] == "STU48"
                            and i["url"] in stu_drop_urls]:
            del items[item_id_key]

    # NMB48休演更新の重複判定に使う候補（取得分と既存分の両方）。
    nmb_candidates_for_cover = []
    if "NMB48" in candidates_by_group:
        for c in candidates_by_group["NMB48"]:
            nmb_candidates_for_cover.append({
                "url": c["url"], "title": c["title"],
                "category": c["category"], "body": c["body_raw"],
                "when": c["published_at"]})
        for item in items.values():
            if item["group"] == "NMB48":
                nmb_candidates_for_cover.append({
                    "url": item["url"], "title": item["title"],
                    "category": item["category"], "body": item.get("body"),
                    "when": parse_iso(item.get("publishedAt"))})

    for group in GROUPS:
        for candidate in candidates_by_group.get(group, []):
            if candidate["url"] in EXCLUDED_URLS:
                continue
            if group == "STU48" and candidate["url"] in stu_drop_urls:
                continue
            if group == "NMB48":
                added = _merge_nmb(items, candidate, now,
                                   nmb_candidates_for_cover)
                if added is not None:
                    new_items.append(added)
                continue
            key = item_id(group, candidate["url"])
            if key in items:
                items[key] = update_item(items[key], candidate)
            else:
                item = new_item(candidate, now)
                if _is_duplicate_of_existing(items, item):
                    # 別URLで再掲された同じ発表。新規にも通知にもしない。
                    continue
                items[key] = item
                new_items.append(item)

    # 分類ルールに合わなくなった既存（前座など）は消す。
    for key in [k for k, i in items.items()
                if classify(i["title"], i["group"]) is None]:
        del items[key]

    # 新しい順に並べて最大300件。
    ordered = sorted(
        items.values(),
        key=lambda i: (i.get("publishedAt") or "", i["id"]),
        reverse=True)
    ordered = ordered[:MAX_ITEMS]
    kept_ids = {i["id"] for i in ordered}
    new_items = [i for i in new_items if i["id"] in kept_ids]
    return ordered, new_items


def _merge_nmb(items, candidate, now, cover_candidates):
    """NMB48候補1件を統合する。新規追加したらそのitem、そうでなければ
    None を返す。同じURLの更新は新しい発表として積み上げる。"""
    same_url = [i for i in items.values() if i["url"] == candidate["url"]]
    body_raw = candidate["body_raw"]
    if not body_raw:
        # 本文が読めない場合は最新版をその場で更新し、推測で新しい
        # 更新があったことにしない。
        if same_url:
            latest = max(same_url, key=lambda i: i.get("publishedAt") or "")
            items[latest["id"]] = update_item(latest, candidate)
            return None
        item = new_item(candidate, now)
        items[item["id"]] = item
        return item
    update_key = nmb_update_key(body_raw)
    for existing in same_url:
        if nmb_update_key(existing.get("body") or "") == update_key:
            items[existing["id"]] = update_item(existing, candidate)
            return None
    # ここから先はこのURLの新しい版（または初回）。
    if candidate["category"] == "schedule" \
            and "スケジュール" in candidate["title"]:
        # スケジュール記事の休演更新で、別に出演メンバー変更記事が
        # ある場合は新規作成しない。
        if is_covered_nmb_absence_update(
                candidate["title"], body_raw, candidate["url"],
                candidate["published_at"], cover_candidates):
            return None
        if same_url and format_body(candidate) is None:
            # チケット販売のみ等の更新で公演の変更がない。
            return None
    item = new_item(candidate, now, update_key, first_time=not same_url)
    if item["id"] in items:
        items[item["id"]] = update_item(items[item["id"]], candidate)
        return None
    if _is_duplicate_of_existing(items, item):
        # 別URLで再掲された同じ発表。新規にも通知にもしない。
        return None
    items[item["id"]] = item
    return item


# ---------- 出力 ----------

def build_feed_xml(items, updated_at, site_url):
    """RSS 2.0。最新50件、title/link/pubDate/description（body冒頭）。"""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        "    <title>48グループ劇場公演 公式発表のお知らせ</title>",
        f"    <link>{xml_escape(site_url)}</link>",
        "    <description>AKB48・SKE48・NMB48・HKT48・NGT48・STU48の"
        "劇場公演スケジュール・出演メンバー・休演に関する公式発表</description>",
        "    <language>ja</language>",
        f"    <lastBuildDate>{format_datetime(updated_at)}</lastBuildDate>",
    ]
    for item in items[:FEED_ITEMS]:
        published = parse_iso(item.get("publishedAt")) or updated_at
        description = re.sub(r"\s+", " ", item.get("body") or "").strip()
        if len(description) > 300:
            description = description[:300] + "…"
        lines.extend([
            "    <item>",
            f"      <title>{xml_escape(item['group'] + ' ' + item['title'])}</title>",
            f"      <link>{xml_escape(item['url'])}</link>",
            f'      <guid isPermaLink="false">{xml_escape(item["id"])}</guid>',
            f"      <pubDate>{format_datetime(published)}</pubDate>",
            f"      <description>{xml_escape(description)}</description>",
            "    </item>",
        ])
    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def load_existing(path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        log(f"既存の {path.name} を読めませんでした: {exc}")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        log(f"既存の {path.name} の形式が想定と違います")
        return None
    return data


def load_resend_request(path):
    """通知再送リクエストを読む。形式が違えば None（再送しない）。"""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        log(f"再送リクエスト {path.name} を読めませんでした: {exc}")
        return None
    if not isinstance(data, dict) \
            or not isinstance(data.get("id"), str) or not data["id"] \
            or not isinstance(data.get("requestId"), str) \
            or not data["requestId"]:
        log(f"再送リクエスト {path.name} の形式が想定と違います")
        return None
    return data


def set_assume_unchanged(out_dir, path, assume):
    """announcements.json の最終確認だけの変更をコミット対象から外す。

    変更がない回も最終確認（lastCheckedAt）は進めたいが、5分ごとに
    コミットすると履歴が膨らむ。ワークフローは取得後に
    announcements.json をそのまま Pages へ公開するので、作業ツリーの
    ファイルだけ新しくして git には変更なしとして扱わせれば、公開
    ページの最終確認は進み、コミットは増えない。次回の取得は
    チェックアウトし直したファイルから始まるので影響も残らない。
    git が使えない環境（ローカル実行など）では何もしない。
    """
    flag = "--assume-unchanged" if assume else "--no-assume-unchanged"
    try:
        subprocess.run(
            ["git", "-C", str(out_dir), "update-index", flag, path.name],
            check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="48グループ劇場公演の公式発表を取得して "
                    "announcements.json / feed.xml を更新する")
    parser.add_argument(
        "--out-dir", type=Path, default=None,
        help="出力先ディレクトリ（既定: スクリプトの親の親＝リポジトリ直下）")
    parser.add_argument(
        "--site-url", default=DEFAULT_SITE_URL,
        help="feed.xml の channel link に使うサイトURL")
    args = parser.parse_args(argv)

    out_dir = args.out_dir or Path(__file__).resolve().parent.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    announcements_path = out_dir / "announcements.json"
    feed_path = out_dir / "feed.xml"
    new_items_path = out_dir / "new_items.json"
    resend_request_path = out_dir / "resend_request.json"

    existing = load_existing(announcements_path)
    existing_items = existing["items"] if existing else []
    existing_by_url = {}
    for item in existing_items:
        # NMB48の複数版がある場合は最新のものを代表にする。
        current = existing_by_url.get(item["url"])
        if current is None or (item.get("publishedAt") or "") \
                >= (current.get("publishedAt") or ""):
            existing_by_url[item["url"]] = item

    now = datetime.now(UTC).replace(microsecond=0)
    candidates_by_group = {}
    failed_groups = []
    fetch_errors = {}
    for group in GROUPS:
        try:
            candidates = fetch_group(group, existing_by_url)
        except Exception as exc:
            # 429等の失敗はそのグループを諦めて次回に回す。失敗は
            # announcements.json の fetchStatus に残して画面でも分かる
            # ようにする（最終確認時刻だけ進んで見えなくならないように）。
            log(f"{group}: 取得失敗のため今回は見送ります: {exc}")
            failed_groups.append(group)
            fetch_errors[group] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        candidates_by_group[group] = candidates
        log(f"{group}: 候補 {len(candidates)} 件")

    if not candidates_by_group and existing is None:
        log("全グループの取得に失敗し、既存データもないため何も書きません")
        new_items_path.write_text("[]\n", encoding="utf-8")
        return 1

    items, new_items = merge(existing_items, candidates_by_group, now)

    # 通知再送: requestId が前回処理分と違う場合だけ、対象の既存発表を
    # 通知用に1回入れる。処理済み requestId は announcements.json に
    # 残してコミットさせるので、次回以降は再送されない。
    resend_request = load_resend_request(resend_request_path)
    resend_pending = False
    if resend_request is not None and (existing or {}).get(
            "notificationResendRequestId") != resend_request["requestId"]:
        target = next(
            (item for item in items if item["id"] == resend_request["id"]),
            None)
        if target is None:
            log(f"再送対象が見つかりません: {resend_request['id']}")
        else:
            if target["id"] not in {item["id"] for item in new_items}:
                new_items.append(target)
            resend_pending = True
            log(f"通知再送を入れました: {target['group']} {target['title']}")

    new_items_path.write_text(
        json.dumps(new_items, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")

    if existing is not None and items == existing_items:
        if not candidates_by_group and not resend_pending:
            log("全グループの取得に失敗したため、最終確認も進めません")
            return 0
        # 発表に変更がなくても、確認した時刻だけは毎回進める。
        # コミットは増やさない（set_assume_unchanged 参照）。
        # ただし再送処理済みの記録は次回に残す必要があるため、
        # 再送があった回だけはコミット対象にする。
        data = dict(existing)
        if candidates_by_group:
            data["lastCheckedAt"] = iso_utc(now)
        data["fetchStatus"] = {"failedGroups": failed_groups,
                               "errors": fetch_errors}
        if resend_pending:
            data["notificationResendRequestId"] = \
                resend_request["requestId"]
        data["items"] = items
        announcements_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        set_assume_unchanged(out_dir, announcements_path, not resend_pending)
        log(f"変更なし（{len(items)} 件）。最終確認だけ更新しました")
        return 0

    data = dict(existing) if existing is not None else {}
    data["updatedAt"] = iso_utc(now)
    data["lastCheckedAt"] = iso_utc(now)
    data["fetchStatus"] = {"failedGroups": failed_groups,
                           "errors": fetch_errors}
    if resend_pending:
        data["notificationResendRequestId"] = resend_request["requestId"]
    data["items"] = items
    announcements_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    set_assume_unchanged(out_dir, announcements_path, False)
    feed_path.write_text(build_feed_xml(items, now, args.site_url),
                         encoding="utf-8")
    log(f"更新しました: {len(items)} 件（通知対象 {len(new_items)} 件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
