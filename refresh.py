"""Refresh the calculator's daily prices from two public, human-readable pages.

Run once per day. --fixtures reads home.html and source.html locally instead.
All paths are relative to this script. No API, item crawling, redirects or retries.
"""
import argparse
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
HOME = "https://mitemprice.kr/"
RING = "거대한 공포"
DETAIL = HOME + "itempricetab.php?name=" + quote(RING) + "&server=scania"

# Accept equipment only. Keep ambiguous job-specific and aggregate prices separate.
GEAR = set("""미트라의 분노|마도서|루즈 컨트롤 머신 마크|마력이 깃든 안대|몽환의 벨트|거대한 공포
고통의 근원|커맨더 포스 이어링|컴플리트 언더컨트롤|창세의 뱃지|블랙 하트|근원의 속삭임
죽음의 맹세|불멸의 유산|황홀한 악몽|굶주리는 핏빛 원혼|리스트레인트 링|컨티뉴어스 링
도미네이터|블랙빈 마크|파풀라투스 마크|오만의 원죄|트와일라이트 마크|에스텔라 이어링
도미네이터 펜던트|데이브레이크 펜던트|골든 클로버 벨트|분노한 자쿰의 벨트|가디언 엔젤 링
마이 마이스터 링|페어리 하트|핑크빛 성배|저주받은 마도서""".replace("\n", "|").split("|"))
ALIASES = {"도미네이터": "도미네이터 펜던트", "마도서": "저주받은 마도서"}
JOBS = ["전사", "마법사", "궁수", "도적", "해적"]
PARTS = {"모자", "상의", "하의", "견장", "장갑", "신발", "망토"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Page(HTMLParser):
    """Collect only the named tables, their headings and server labels."""
    labels = {"header1", "header2", "eternalFilterScania", "itemName", "itemServer", "latestPrice"}
    grids = {"simpleItemsTable1", "simpleItemsTable2", "priceHistoryTable"}

    def __init__(self, html):
        super().__init__()
        self.text, self.tables = {}, {}
        self.label = self.grid = self.cell = None
        self.feed(html)
        self.close()
        require(not self.grid and not self.label, "Incomplete page")

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        ident = attrs.get("id")
        classes = attrs.get("class", "").split()
        if "movers-title" in classes:
            ident = "daily"
        if ident in self.labels or ident == "daily":
            require(ident not in self.text, "Duplicate label")
            if ident == "eternalFilterScania":
                require("active" in classes, "Unexpected equipment server")
            self.label, self.label_tag = ident, tag
            self.text[ident] = ""
        if tag == "table" and "eternal-table" in classes:
            ident = "eternal"
        if ident in self.grids or ident == "eternal":
            require(not self.grid and ident not in self.tables, "Duplicate table")
            self.grid, self.grid_tag = ident, tag
            self.tables[ident] = []
        elif self.grid and tag == "tr":
            self.tables[self.grid].append([])
        elif self.grid and tag in ("th", "td"):
            self.cell = []

    def handle_data(self, data):
        if self.label:
            self.text[self.label] += data.strip()
        if self.cell is not None and data.strip():
            self.cell.append(data.strip())

    def handle_endtag(self, tag):
        if self.label and tag == self.label_tag:
            self.label = None
        if self.grid and tag in ("th", "td"):
            self.tables[self.grid][-1].append(" ".join(self.cell))
            self.cell = None
        if self.grid and tag == self.grid_tag:
            self.grid = None


def amount(value, *, raw=False):
    match = re.fullmatch(r"([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(\.[0-9]{1,8})?\s*([억만]?)", value)
    require(match, "Invalid price")
    integral, fraction, suffix = match.groups()
    require(not raw or not (fraction or suffix), "Expected integer mesos")
    scale = 1 if raw else 10_000 if suffix == "만" else 100_000_000
    value = Decimal(integral.replace(",", "") + (fraction or "")) * scale
    require(0 < value <= 9_007_199_254_740_991 and value == int(value), "Price out of range")
    return int(value)


def quote_day(mmdd, anchor):
    # New Year's Day often includes older records from December.
    month, day = map(int, mmdd.split("/"))
    year = anchor.year - ((month, day) > (anchor.month, anchor.day))
    return date(year, month, day)


def snapshot(home_html, detail_html, today):
    home, detail = Page(home_html), Page(detail_html)
    require(detail.text["itemName"] == RING and detail.text["itemServer"] == "서버: 본 서버",
            "Unexpected item or server")
    latest = detail.tables["priceHistoryTable"][0]
    require(len(latest) == 4, "Unexpected item history")
    day, exact = date.fromisoformat(latest[0]), amount(latest[1], raw=True)
    require(exact == amount(detail.text["latestPrice"], raw=True), "Item price inconsistent")
    require(today is None or 0 <= (today-day).days <= 3, "Stale or future market date")
    daily = re.match(r"(\d{1,2}/\d{1,2})\s*시세 변동", home.text["daily"])
    require(daily and quote_day(daily[1], day) == day, "Pages disagree on quote date")

    items = {}

    def add(name, price, stamp, source, job=""):
        require((name, job) not in items, "Duplicate equipment quote")
        items[name, job] = dict(name=name, meso=price, date=stamp.isoformat(), job=job, sourceName=source)

    for index in ("1", "2"):
        require(re.sub(r"\s+", "", home.text["header"+index]) == "단위:억/서버:본서버",
                "Unexpected featured units or server")
        for label, value, _change in home.tables["simpleItemsTable"+index]:
            stamp, source = label.split(" ", 1)
            if source not in GEAR:
                continue
            stamp = quote_day(stamp, day)
            price = amount(value)
            if source == RING:
                require(stamp == day and abs(price-exact) <= 500_000, "Ring quotes disagree")
                price = exact
            add(ALIASES.get(source, source), price, stamp, source)
    require((RING, "") in items and len(items) >= 16, "Incomplete featured equipment table")

    # This table has no per-cell timestamp. Use the homepage's daily reference date.
    head, subhead, *rows = home.tables["eternal"]
    require(home.text["eternalFilterScania"] == "본 서버", "Unexpected equipment server")
    require(["마법사" if s == "법사" else s for s in head] == ["부위", *JOBS]
            and subhead == ["가격", "변동"] * len(JOBS), "Unexpected job or price columns")
    require({row[0] for row in rows} == PARTS, "Unexpected equipment slots")
    for slot, *cells in rows:
        require(len(cells) == 2 * len(JOBS), "Wrong number of occupation quotes")
        name = "에테르넬 " + ("숄더" if slot == "견장" else slot)
        for job, value in zip(JOBS, cells[::2]):
            add(name, amount(value), day, f"에테르넬 {slot}", job)
    return {"date": day.isoformat(), "items": list(items.values())}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url):
    request = Request(url, headers={"User-Agent": "MapleGearCalc/1.0 (daily public price summary)"})
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        require(response.status == 200 and response.headers.get_content_type() == "text/html",
                "Expected a public HTML page")
        body = response.read(2_000_001)
        require(len(body) <= 2_000_000, "Unexpected response size")
        return body.decode("utf-8-sig")


def save(data, target):
    if target.exists():
        old = json.loads(target.read_text(encoding="utf-8"))
        require(data["date"] >= old["date"], "Refusing to replace a newer snapshot")
        dates = {(r["name"], r["job"]): r["date"] for r in data["items"]}
        for row in old["items"]:
            key = row["name"], row["job"]
            require(dates.get(key, "") >= row["date"], f"Missing or older quote for {key}")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(dir=target.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(payload, encoding="utf-8", newline="\n")
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", action="store_true", help="use only local test pages")
    if parser.parse_args().fixtures:
        data = snapshot((ROOT / "home.html").read_text(encoding="utf-8-sig"),
                        (ROOT / "source.html").read_text(encoding="utf-8-sig"), None)
    else:
        data = snapshot(fetch(HOME), fetch(DETAIL), datetime.now(KST).date())
    save(data, ROOT / "prices.json")
    print(f"{data['date']}: {len(data['items'])} equipment quotes")


if __name__ == "__main__":
    main()
