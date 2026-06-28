#!/usr/bin/env python3
"""シーズン別アニメ情報TSVを生成する

3つのデータソースを組み合わせてTSVを生成します:
  1. animatetimes.com からアニメタイトル一覧を取得
  2. anime.nicovideo.jp からニコニコ初回放送日時を取得（--no-niconico で省略可）
  3. AniList から公式サイトURLを取得

出力列: タイトル / 配信サイト / 公式サイト / 初回放送日 / 曜日 / 時間

例:
  python build_anime_tsv.py --year 2026 --season summer
  python build_anime_tsv.py --year 2026 --season summer --no-niconico  # 公式URLのみ
  python build_anime_tsv.py --year 2026 --season summer \\
      --niconico-url https://group.kadokawa.co.jp/information/...  # URL手動指定
"""

import argparse
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE_URL = "https://www.animatetimes.com"
ANILIST_URL = "https://graphql.anilist.co"

SEASON_MAP = {
    "spring": "春", "summer": "夏", "autumn": "秋", "winter": "冬",
    "春": "春", "夏": "夏", "秋": "秋", "冬": "冬",
}
SEASON_EN = {"春": "spring", "夏": "summer", "秋": "autumn", "冬": "winter"}
SEASON_ANILIST = {"春": "SPRING", "夏": "SUMMER", "秋": "FALL", "冬": "WINTER"}
SEASON_NICOVIDEO = {"春": "spring", "夏": "summer", "秋": "fall", "冬": "winter"}
NICOVIDEO_BASE = "https://anime.nicovideo.jp/period"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
}


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8")


# ---------------------------------------------------------------------------
# animatetimes.com パーサー
# ---------------------------------------------------------------------------

class _TagLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(); self._in = False; self._href = ""; self._text = ""; self.links = []

    def handle_starttag(self, tag, attrs):
        if tag != "a": return
        href = dict(attrs).get("href", "")
        if re.search(r"/tag/details\.php\?id=\d+", href):
            self._in = True; self._href = href; self._text = ""

    def handle_endtag(self, tag):
        if tag == "a" and self._in:
            self._in = False; self.links.append((self._href, self._text.strip()))

    def handle_data(self, data):
        if self._in: self._text += data


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(); self._in = False; self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag == "title": self._in = True

    def handle_endtag(self, tag):
        if tag == "title": self._in = False

    def handle_data(self, data):
        if self._in: self.title += data


class _PrevSeasonParser(HTMLParser):
    def __init__(self):
        super().__init__(); self._in = False; self._href = ""; self._text = ""; self.prev_href = None

    def handle_starttag(self, tag, attrs):
        if tag != "a": return
        href = dict(attrs).get("href", "")
        if re.search(r"/tag/details\.php\?id=\d+", href):
            self._in = True; self._href = href; self._text = ""

    def handle_endtag(self, tag):
        if tag == "a" and self._in:
            self._in = False
            if self._text.strip().startswith("＜＜"):
                self.prev_href = self._href

    def handle_data(self, data):
        if self._in: self._text += data


class _TOCParser(HTMLParser):
    def __init__(self):
        super().__init__(); self._in = False; self._text = ""; self.anchors = []

    def handle_starttag(self, tag, attrs):
        if tag != "a": return
        if re.fullmatch(r"#\d+", dict(attrs).get("href", "")):
            self._in = True; self._text = ""

    def handle_endtag(self, tag):
        if tag == "a" and self._in:
            self._in = False
            if t := self._text.strip(): self.anchors.append(t)

    def handle_data(self, data):
        if self._in: self._text += data


MAX_CHAIN_HOPS = 24


def find_season_url(year: int, season_ja: str) -> str | None:
    html = fetch(f"{BASE_URL}/")
    tp = _TagLinkParser(); tp.feed(html)
    start_url = None
    for href, text in tp.links:
        if text.strip() == season_ja + "アニメ":
            start_url = (BASE_URL + href) if href.startswith("/") else href
            break
    if start_url is None:
        return None

    current_url = start_url
    for hop in range(MAX_CHAIN_HOPS + 1):
        try:
            page_html = fetch(current_url)
        except Exception:
            return None
        tp2 = _TitleParser(); tp2.feed(page_html)
        m = re.search(r"(\d{4})", tp2.title)
        if not m:
            return None
        page_year = int(m.group(1))
        if page_year == year and f"{year}{season_ja}アニメ" in tp2.title:
            return current_url
        if page_year < year:
            return None
        if hop == MAX_CHAIN_HOPS:
            return None
        pp = _PrevSeasonParser(); pp.feed(page_html)
        if pp.prev_href is None:
            return None
        current_url = (BASE_URL + pp.prev_href) if pp.prev_href.startswith("/") else pp.prev_href
    return None


def scrape_toc(url: str) -> list[str]:
    html = fetch(url)
    p = _TOCParser(); p.feed(html)
    seen: set[str] = set(); titles: list[str] = []
    for t in p.anchors:
        if t not in seen:
            seen.add(t); titles.append(t)
    return titles


# ---------------------------------------------------------------------------
# KADOKAWAプレスリリース ニコニコスケジュールパーサー
# ---------------------------------------------------------------------------

def _preprocess_kadokawa_title(title: str) -> str:
    """'Animatica「タイトル」' のようなプレフィックスを除去する"""
    m = re.match(r'Animatica[「『](.+?)[」』]$', title)
    return m.group(1) if m else title


def parse_niconico_schedule(html: str) -> dict[str, tuple[str, str, str]]:
    """HTMLから初回配信スケジュールを抽出。戻り値: {タイトル: (日付, 曜日, 時間)}"""
    text = re.sub(r'<br\s*/?>', '\n', html, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('\xa0', ' ').replace('&nbsp;', ' ').replace('&amp;', '&')

    m = re.search(r'初回配信スケジュール(.*?)(?:継続作品|$)', text, re.DOTALL)
    if not m:
        return {}

    schedule: dict[str, tuple[str, str, str]] = {}
    current_date = current_weekday = ""
    for line in m.group(1).split('\n'):
        line = line.strip()
        if not line:
            continue
        dm = re.match(r'(\d+月\d+日)[（\(]([^）\)]+)[）\)]', line)
        if dm:
            current_date, current_weekday = dm.group(1), dm.group(2)
            continue
        em = re.match(r'(\d+)時(\d+)分～\s*(.+)', line)
        if em and current_date:
            h, mn = int(em.group(1)), int(em.group(2))
            title = re.sub(r'[　\s]+', ' ', em.group(3)).strip()
            title = _preprocess_kadokawa_title(title)
            schedule[title] = (current_date, current_weekday, f"{h}:{mn:02d}")
    return schedule


SEASON_MONTHS = {"春": {4, 5, 6}, "夏": {7, 8, 9}, "秋": {10, 11, 12}, "冬": {1, 2, 3}}


def parse_nicovideo_schedule(html: str, season_ja: str) -> dict[str, tuple[str, str, str]]:
    """anime.nicovideo.jp からニコニコ初回放送スケジュールを抽出。
    <li class="_1cikJ"> ブロック単位でパースし、対象シーズンの月の作品のみ返す。
    戻り値: {タイトル: (日付, 曜日, 時間)}
    """
    valid_months = SEASON_MONTHS[season_ja]
    schedule: dict[str, tuple[str, str, str]] = {}

    for block in html.split('<li class="_1cikJ">')[1:]:
        title_m = re.search(r'<h2 class="_1Dn93">(.+?)</h2>', block)
        if not title_m:
            continue
        title = _preprocess_kadokawa_title(title_m.group(1).strip())

        # ニコ動優先、取得できなければニコ生にフォールバック
        dt_str = None
        for prefix in ("ニコ動", "ニコ生"):
            m = re.search(rf'<p>{prefix} (\d+/\d+\([^)]+\)\d+:\d+)～</p>', block)
            if m:
                dt_str = m.group(1)
                break

        if not dt_str:
            continue

        dm = re.match(r'(\d+)/(\d+)\(([^)]+)\)(\d+:\d+)', dt_str)
        if not dm:
            continue

        month = int(dm.group(1))
        if month not in valid_months:
            continue  # 他シーズンからの継続作品を除外

        day, weekday, time_str = dm.group(2), dm.group(3), dm.group(4)
        schedule[title] = (f"{month}月{day}日", weekday, time_str)

    return schedule


def fetch_niconico_schedule(
    url: str | None, year: int, season_ja: str
) -> dict[str, tuple[str, str, str]]:
    """ニコニコ初回放送スケジュールを取得する。
    url が None の場合は anime.nicovideo.jp から自動取得。
    url が指定された場合はドメインで使用パーサーを自動判別。
    """
    if url is None:
        url = f"{NICOVIDEO_BASE}/{year}-{SEASON_NICOVIDEO[season_ja]}.html"

    html = fetch(url)

    if "nicovideo.jp" in url:
        return parse_nicovideo_schedule(html, season_ja)
    else:
        return parse_niconico_schedule(html)


# ---------------------------------------------------------------------------
# タイトル正規化・マッチング
# ---------------------------------------------------------------------------

def normalize(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r'【[^】]*】', '', s)
    s = re.sub(r'[　 \s「」『』〈〉《》\[\]()]', '', s)
    s = s.replace('Ⅱ', 'II').replace('Ⅲ', 'III').replace('Ⅳ', 'IV')
    s = s.replace('第2期', '2期').replace('第3期', '3期').replace('第二期', '2期')
    s = s.replace('第2クール', '2クール').replace('第二クール', '2クール')
    return s.lower()


def match_title(title: str, norm_map: list[tuple[str, any]]) -> any:
    """norm_map: [(normalized_key, value)] からタイトルにマッチする value を返す"""
    norm = normalize(title)
    for nk, v in norm_map:
        if norm == nk:
            return v
    for nk, v in norm_map:
        if nk and (norm.startswith(nk) or nk.startswith(norm)):
            if abs(len(norm) - len(nk)) <= 8:
                return v
    return None


# ---------------------------------------------------------------------------
# AniList 公式サイトURL取得
# ---------------------------------------------------------------------------

ANILIST_QUERY = """
query ($page: Int, $year: Int, $season: MediaSeason) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    media(season: $season, seasonYear: $year, type: ANIME) {
      title { native romaji }
      externalLinks { site url type }
    }
  }
}
"""


def anilist_post(query: str, variables: dict) -> dict:
    payload = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        ANILIST_URL, data=payload,
        headers={**HEADERS, "Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def fetch_anilist_official_urls(year: int, season_ja: str) -> list[tuple[str, str, str]]:
    """戻り値: [(norm_native, norm_romaji, official_url)]"""
    season = SEASON_ANILIST[season_ja]
    all_media: list[dict] = []
    page = 1
    while True:
        data = anilist_post(ANILIST_QUERY, {"page": page, "year": year, "season": season})
        pd = data["data"]["Page"]
        all_media.extend(pd["media"])
        if not pd["pageInfo"]["hasNextPage"]:
            break
        page += 1
        time.sleep(0.8)

    def official_url(media: dict) -> str:
        for link in media.get("externalLinks", []):
            if link["type"] == "INFO" and link["site"] == "Official Site":
                return link["url"]
        return ""

    return [
        (normalize(m["title"]["native"] or ""),
         normalize(m["title"]["romaji"] or ""),
         official_url(m))
        for m in all_media
    ]


def find_anilist_url(title: str, norm_triples: list[tuple[str, str, str]]) -> str:
    norm = normalize(title)
    for nn, nr, url in norm_triples:
        if norm in (nn, nr):
            return url
    for nn, nr, url in norm_triples:
        if nn and (norm.startswith(nn) or nn.startswith(norm)):
            return url
        if nr and (norm.startswith(nr) or nr.startswith(norm)):
            return url
    return ""


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="シーズン別アニメ情報TSVを生成する",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例:\n"
            "  python build_anime_tsv.py --year 2026 --season summer \\\n"
            "      --niconico-url https://group.kadokawa.co.jp/information/...\n"
            "  python build_anime_tsv.py --year 2025 --season winter\n"
        ),
    )
    parser.add_argument("--year", type=int, required=True, help="対象年 (例: 2026)")
    parser.add_argument(
        "--season", required=True,
        help="シーズン: spring/summer/autumn/winter または 春/夏/秋/冬",
    )
    nico_group = parser.add_mutually_exclusive_group()
    nico_group.add_argument(
        "--niconico-url",
        help="ニコニコスケジュールページのURLを手動指定（省略時: anime.nicovideo.jp を自動取得）",
    )
    nico_group.add_argument(
        "--no-niconico",
        action="store_true",
        help="ニコニコ初回放送情報の取得をスキップする",
    )
    parser.add_argument(
        "--url",
        help="animatetimesのページURLを直接指定（自動検索をスキップ）",
    )
    out_group = parser.add_mutually_exclusive_group()
    out_group.add_argument(
        "--output",
        help="出力ファイルパス（省略時: results/anime_YYYY_season.txt）",
    )
    out_group.add_argument(
        "--stdout",
        action="store_true",
        help="ファイルに保存せず標準出力に出力する（進捗はstderrへ）",
    )
    args = parser.parse_args()

    season_ja = SEASON_MAP.get(args.season)
    if season_ja is None:
        print(
            f"エラー: 不明なシーズン '{args.season}'\n"
            "  spring/summer/autumn/winter または 春/夏/秋/冬 を指定してください",
            file=sys.stderr,
        )
        sys.exit(1)
    season_en = SEASON_EN[season_ja]
    log = sys.stderr if args.stdout else sys.stdout

    # 1. animatetimes タイトル一覧
    if args.url:
        at_url = args.url
        print(f"URL (指定): {at_url}", file=log)
    else:
        print(f"{args.year}年{season_ja}アニメのページを検索中...", file=log)
        at_url = find_season_url(args.year, season_ja)
        if at_url is None:
            print(
                "エラー: ページが見つかりませんでした。--url で直接指定してください",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"URL: {at_url}", file=log)

    print("タイトル一覧を取得中...", file=log)
    titles = scrape_toc(at_url)
    if not titles:
        print("エラー: タイトルが取得できませんでした", file=sys.stderr)
        sys.exit(1)
    print(f"  {len(titles)} 件", file=log)

    # 2. ニコニコスケジュール
    nico_norm_map: list[tuple[str, tuple[str, str, str]]] = []
    if not args.no_niconico:
        nico_url = args.niconico_url or f"{NICOVIDEO_BASE}/{args.year}-{SEASON_NICOVIDEO[season_ja]}.html"
        print(f"ニコニコスケジュールを取得中... ({nico_url})", file=log)
        raw_schedule = fetch_niconico_schedule(args.niconico_url, args.year, season_ja)
        nico_norm_map = [(normalize(k), v) for k, v in raw_schedule.items()]
        print(f"  {len(nico_norm_map)} 件", file=log)

    # 3. AniList 公式サイトURL
    print("AniList から公式サイトURLを取得中...", file=log)
    anilist_triples = fetch_anilist_official_urls(args.year, season_ja)
    print(f"  {len(anilist_triples)} 件", file=log)

    # 4. TSV生成
    def write_tsv(f):
        nico_matched = 0
        f.write("\t".join(["タイトル", "配信サイト", "公式サイト", "初回放送日", "曜日", "時間"]) + "\n")
        for title in titles:
            official_url = find_anilist_url(title, anilist_triples)
            nico = match_title(title, nico_norm_map) if nico_norm_map else None
            if nico:
                date, weekday, time_str = nico
                f.write("\t".join([title, "ニコニコ", official_url, date, weekday, time_str]) + "\n")
                nico_matched += 1
            else:
                f.write("\t".join([title, "", official_url, "", "", ""]) + "\n")
        return nico_matched

    if args.stdout:
        nico_matched = write_tsv(sys.stdout)
    else:
        output_path = (
            Path(args.output) if args.output
            else Path(__file__).parent.parent / "results" / f"anime_{args.year}_{season_en}.txt"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            nico_matched = write_tsv(f)
        print(f"\n完了: {len(titles)} 件 → {output_path}", file=log)

    if nico_norm_map:
        print(f"  ニコニコ配信あり: {nico_matched} 件 / 記載なし: {len(titles) - nico_matched} 件", file=log)


if __name__ == "__main__":
    main()
