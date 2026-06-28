#!/usr/bin/env python3
"""animatetimes.com からシーズン別アニメタイトル一覧を取得する"""

import argparse
import re
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE_URL = "https://www.animatetimes.com"

SEASON_MAP = {
    "spring": "春",
    "summer": "夏",
    "autumn": "秋",
    "winter": "冬",
    "春": "春",
    "夏": "夏",
    "秋": "秋",
    "冬": "冬",
}

SEASON_EN = {"春": "spring", "夏": "summer", "秋": "autumn", "冬": "winter"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
}


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset)


class _TagLinkParser(HTMLParser):
    """トップページから /tag/details.php?id= リンクと周辺テキストを収集する"""

    def __init__(self) -> None:
        super().__init__()
        self._in_link = False
        self._current_href = ""
        self._current_text = ""
        self.links: list[tuple[str, str]] = []  # (href, text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str]]) -> None:
        if tag != "a":
            return
        d = dict(attrs)
        href = d.get("href", "")
        if re.search(r"/tag/details\.php\?id=\d+", href):
            self._in_link = True
            self._current_href = href
            self._current_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
            self.links.append((self._current_href, self._current_text.strip()))

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._current_text += data


class _TitleParser(HTMLParser):
    """ページの <title> テキストを取得する"""

    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str]]) -> None:
        if tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


class _PrevSeasonParser(HTMLParser):
    """＜＜ で始まるリンクテキストを持つ <a> タグの href を取得する"""

    def __init__(self) -> None:
        super().__init__()
        self._in_link = False
        self._current_href = ""
        self._current_text = ""
        self.prev_href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str]]) -> None:
        if tag != "a":
            return
        d = dict(attrs)
        href = d.get("href", "")
        if re.search(r"/tag/details\.php\?id=\d+", href):
            self._in_link = True
            self._current_href = href
            self._current_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
            if self._current_text.strip().startswith("＜＜"):
                self.prev_href = self._current_href

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._current_text += data


class _TOCParser(HTMLParser):
    """ページ内の <a href="#数字"> リンクテキストをすべて収集する"""

    def __init__(self) -> None:
        super().__init__()
        self._in_link = False
        self._current_text = ""
        self.anchors: list[tuple[str, str]] = []  # (href, text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str]]) -> None:
        if tag != "a":
            return
        d = dict(attrs)
        href = d.get("href", "")
        if re.fullmatch(r"#\d+", href):
            self._in_link = True
            self._current_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
            text = self._current_text.strip()
            if text:
                self.anchors.append(("", text))  # テキストのみ保持

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._current_text += data


MAX_CHAIN_HOPS = 24  # 約 6 年分 (1 年 = 4 シーズン)


def find_season_url(year: int, season_ja: str) -> str | None:
    """シーズンページURLを検索する。
    トップページから同じシーズンタイプのリンクを起点に ＜＜ リンクを辿って目的の年を探す。
    """
    html = fetch(f"{BASE_URL}/")
    tag_parser = _TagLinkParser()
    tag_parser.feed(html)

    # トップページから season_ja に一致するナビゲーションリンクを取得
    start_url: str | None = None
    for href, text in tag_parser.links:
        if text.strip() == season_ja + "アニメ":
            start_url = BASE_URL + href if href.startswith("/") else href
            break

    if start_url is None:
        return None

    current_url = start_url
    for hop in range(MAX_CHAIN_HOPS + 1):
        try:
            page_html = fetch(current_url)
        except Exception:
            return None

        title_parser = _TitleParser()
        title_parser.feed(page_html)
        title = title_parser.title

        m = re.search(r"(\d{4})", title)
        if not m:
            return None
        page_year = int(m.group(1))

        if page_year == year and f"{year}{season_ja}アニメ" in title:
            return current_url

        # 求める年より古くなったら終了
        if page_year < year:
            return None

        if hop == MAX_CHAIN_HOPS:
            return None

        # ＜＜ リンクを辿る
        prev_parser = _PrevSeasonParser()
        prev_parser.feed(page_html)
        if prev_parser.prev_href is None:
            return None

        current_url = (
            BASE_URL + prev_parser.prev_href
            if prev_parser.prev_href.startswith("/")
            else prev_parser.prev_href
        )

    return None


def scrape_toc(url: str) -> list[str]:
    """ページの目次（#N アンカーリンク）からアニメタイトルを取得する"""
    html = fetch(url)
    parser = _TOCParser()
    parser.feed(html)

    # 重複除去しつつ順序を保持
    seen: set[str] = set()
    titles: list[str] = []
    for _, text in parser.anchors:
        if text not in seen:
            seen.add(text)
            titles.append(text)

    return titles


def main() -> None:
    parser = argparse.ArgumentParser(
        description="animatetimes.com のアニメタイトル一覧を取得してファイルに保存する",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例:\n"
            "  python fetch_anime_list.py --year 2026 --season summer\n"
            "  python fetch_anime_list.py --year 2026 --season 夏\n"
            "  python fetch_anime_list.py --year 2026 --season summer --output my_list.txt"
        ),
    )
    parser.add_argument("--year", type=int, required=True, help="対象年 (例: 2026)")
    parser.add_argument(
        "--season",
        required=True,
        help="シーズン: spring/summer/autumn/winter または 春/夏/秋/冬",
    )
    out_group = parser.add_mutually_exclusive_group()
    out_group.add_argument(
        "--output",
        help="出力ファイルパス (省略時: results/anime_YYYY_season.txt)",
    )
    out_group.add_argument(
        "--stdout",
        action="store_true",
        help="ファイルに保存せず標準出力に出力する",
    )
    parser.add_argument(
        "--url",
        help="対象ページURLを直接指定 (自動検索をスキップ)",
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

    if args.url:
        url = args.url
        print(f"URL: {url}", file=log)
    else:
        print(f"{args.year}年{season_ja}アニメのページを探しています...", file=log)
        url = find_season_url(args.year, season_ja)
        if url is None:
            print(
                f"エラー: {args.year}年{season_ja}アニメのページが見つかりませんでした\n"
                "  --url オプションでURLを直接指定してください",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"URL: {url}", file=log)

    print("タイトル一覧を取得中...", file=log)
    titles = scrape_toc(url)

    if not titles:
        print("エラー: タイトルが取得できませんでした", file=sys.stderr)
        sys.exit(1)

    if args.stdout:
        for title in titles:
            print(title)
    else:
        if args.output:
            output_path = Path(args.output)
        else:
            output_path = (
                Path(__file__).parent.parent / "results" / f"anime_{args.year}_{season_en}.txt"
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w", encoding="utf-8") as f:
            f.write(f"# {args.year}年{season_ja}アニメ 一覧（全{len(titles)}作品）\n\n")
            for title in titles:
                f.write(f"{title}\n")

        print(f"完了: {len(titles)}作品 → {output_path}")


if __name__ == "__main__":
    main()
