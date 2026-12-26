"""TAIFEX OpenAPI TX near-month collector for Linux, Python 3.11+."""
import argparse
import fcntl
import gzip
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")
API = "https://openapi.taifex.com.tw/v1/"
NOTICE = ("金融監督管理委員會證券期貨局／臺灣期貨交易所　每日期貨每筆成交資料"
          "（年份及每日批次見 Date，原始版本見 RawSHA，資料集 20668） https://data.gov.tw/dataset/20668 。"
          "此開放資料依政府資料開放授權條款第 1 版進行公眾釋出，使用者於遵守本條款各項規定之前提下，"
          "得利用之。https://data.gov.tw/license")
HEADER = "交易日期,商品代號,到期月份(週別),成交時間,成交價格,成交數量(B+S),近月價格,遠月價格,開盤集合競價"
REPORT = "日期,契約代號,到期月份(週別),交易時段,合計成交量,開盤價,最高價,最低價,最後成交價"
BLOCKS = "交易日期,契約,到期月份(週別),交易時段,成交數量"
PENDING = "夜盤先收，待日報複核"
MATCH = "日報相符"
MiB = 1 << 20
LIMIT = {"TimeAndSalesData": 200*MiB, "DailyMarketReportFut": 8*MiB, "BlockTrade": 4*MiB}
CLOSED = {
    2026: "0101 0212 0213 0216 0217 0218 0219 0220 0227 0403 0406 0501 0619 0925 0928 1009 1023 1026 1225".split(),
    2027: "0101 0202 0203 0204 0205 0208 0209 0210 0301 0405 0406 0430 0609 0915 0928 1011 1025 1224 1231".split(),
}


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def is_open(d):
    require(d.year in CLOSED, f"請先更新 {d.year} 年期交所行事曆")
    return d.weekday() < 5 and d.strftime("%m%d") not in CLOSED[d.year]


def adjacent(d, step=1):
    while True:
        d += timedelta(days=step)
        if is_open(d):
            return d


def front(d):
    mid = d.replace(day=15)
    expiry = adjacent(mid + timedelta(days=(2 - mid.weekday()) % 7 - 1))
    month = mid if d <= expiry else mid + timedelta(days=31)
    return month.strftime("%Y%m"), d == expiry


def uint(s, limit=2147483647):
    require(0 < len(s) <= 10 and s.isascii() and s.isdecimal() and int(s) <= limit,
            "成交價量或時間格式錯誤")
    return int(s)


def ymd(s):
    require(re.fullmatch(r"[0-9]{8}", s), "日期格式錯誤")
    return date.fromisoformat(s)


class Session:
    def __init__(self, trading, start, kind, header):
        self.month, expiry = front(trading)
        self.key = trading.isoformat(), kind
        self.start = start.isoformat()
        self.begin, self.end = (54000, 104400) if kind == "night" else (31500, 48600 if expiry else 49500)
        self.data = bytearray(header)
        self.count = self.last = self.volume = self.spread = 0

    def add(self, fields, sec, original):
        _, _, contracts, _, px, q, near, far, flag = fields
        months = contracts.split("/")
        require(len(months) <= 2 and all(re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", m) for m in months),
                "到期月份格式錯誤")
        first = months[0]
        require(first >= self.month and (first != self.month or sec <= self.end), "契約已到期")
        qty = uint(q, 2000000000)
        require(qty > 0 and qty % 2 == 0 and flag in ("", "*"), "雙邊數量或集合競價欄異常")
        if len(months) == 2:
            a, b = uint(near), uint(far)
            require(months[1] > first and qty % 4 == 0 and min(a, b) > 0
                    and re.fullmatch(r"[+-]?[0-9]+", px) and int(px) == b-a, "價差資料有誤")
            if first == self.month:
                self.spread += qty // 4
                require(self.spread <= 2147483647, "價差量過大")
            return
        price = uint(px)
        require(len(px) <= 9 and price > 0 and near in ("", "-") and far in ("", "-"), "單月成交有誤")
        if first != self.month:
            return
        if not self.count:
            require(sec <= self.begin + 60, "缺開盤資料")
            self.op = self.high = self.low = price
        else:
            require(0 <= sec - self.last <= 1800, "時間倒序或中斷超過 30 分鐘")
        self.high, self.low = max(self.high, price), min(self.low, price)
        self.last, self.close = sec, price
        self.volume += qty // 2
        self.count += 1
        self.data.extend(original)
        require(self.volume <= 2147483647 and self.count <= 2000000 and len(self.data) < 100*MiB,
                "盤別超過容量限制")

    def stats(self):
        return dict(Date=self.key[0], Part=self.key[1], Month=self.month, Start=self.start,
                    Count=self.count, Volume=self.volume, SHA=sha(self.data))


def scan(raw):
    require(0 < len(raw) <= LIMIT["TimeAndSalesData"] and raw.endswith(b"\n"), "逐筆檔空白、過大或截斷")
    stream = io.BytesIO(raw)
    head = stream.readline(601)
    require(len(head) <= 600 and head.decode("utf-8-sig").strip() == HEADER, "不是期交所九欄逐筆檔")
    parts = {}
    trading = None
    for row, line in enumerate(stream, 2):
        require(row <= 5000000 and 12 <= len(line) <= 8192 and line[8] == 44
                and line.count(b",") == 8 and not re.search(rb'[\0"<>]', line), f"第 {row} 列格式有誤")
        text = line.decode("utf-8")
        product = text.split(",", 2)[1].strip()
        require(product, f"第 {row} 列商品空白")
        if product != "TX":
            continue
        fields = [x.strip() for x in text.split(",")]
        civil = ymd(fields[0])
        clock = uint(fields[3], 235959)
        require(len(fields[3]) <= 6 and clock // 100 % 100 < 60 and clock % 100 < 60, "時間格式錯誤")
        sec = clock // 10000 * 3600 + clock // 100 % 100 * 60 + clock % 100
        night = sec >= 54000 or sec <= 18000
        require(night or 31500 <= sec <= 49500, "非交易時段")
        if sec <= 18000:
            civil -= timedelta(days=1)
            sec += 86400
        if trading is None:
            require(is_open(civil), "開盤日休市")
            trading = adjacent(civil) if night else civil
            evening = civil if night else adjacent(trading, -1)
        require(civil == (evening if night else trading), "逐筆混有其他交易日")
        kind = "night" if night else "day"
        if kind not in parts:
            parts[kind] = Session(trading, civil, kind, head)
        parts[kind].add(fields, sec, line)
    require(parts, "查無 TX")
    for part in parts.values():
        require(part.count >= 1000 and part.last >= part.end-120, "資料不足或缺收盤")
    return parts


def report_rows(data, fields, month):
    require(data and len(data) <= 8*MiB and not re.search(rb"[\0<>]", data), "報表格式錯誤")
    lines = data.decode("utf-8-sig").strip().split("\n")
    names = [s.strip() for s in lines[0].split(",")]
    require(len(names) == len(set(names)), "報表欄位重複")
    indexes = [names.index(key) for key in fields.split(",")]
    day, rows = None, []
    for line in lines[1:]:
        cells = line.split(",")
        require(len(cells) == len(names), "報表欄數錯誤")
        d, symbol, contract, session, *values = [cells[i].strip() for i in indexes]
        if symbol != "TX":
            continue
        require(day in (None, d), "報表混有其他交易日")
        day = d
        if contract == month:
            require(session in ("一般", "盤後"), "報表盤別錯誤")
            rows.append(("day" if session == "一般" else "night", values))
    require(day, "報表沒有 TX")
    return ymd(day).isoformat(), rows


def verify(parts, report=None, blocks=None):
    sample = next(iter(parts.values()))
    expected = sample.key[0]
    if report is None:
        require("day" not in parts and blocks is None, "日盤須有同日報表")
        return PENDING
    day, rows = report_rows(report, REPORT, sample.month)
    if day < expected and "day" not in parts and blocks is None:
        return PENDING
    require(day == expected and len(dict(rows)) == len(rows), "日報日期不同或盤別重複")
    left = {}
    for kind, p in parts.items():
        require(kind in dict(rows), "日報缺少同盤近月")
        total, *prices = map(uint, dict(rows)[kind])
        require(prices == [p.op, p.high, p.low, p.close], "開高低收不符")
        left[kind] = total - p.volume - p.spread
        require(left[kind] >= 0, "單月與價差合計超過日報")
    if any(left.values()) and blocks is None:
        return None  # Fetch BlockTrade only when it can explain a difference.
    if blocks is not None:
        day, rows = report_rows(blocks, BLOCKS, sample.month)
        require(day == expected, "鉅額交易日期不符")
        for kind, values in rows:
            qty = uint(values[0])
            if kind in left:
                left[kind] -= qty
    require(not any(left.values()), "單月、價差與鉅額合計不符日報")
    return MATCH


def atomic(path, data, *, new=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".partial-", delete=False) as tmp:
        stage = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.fsync(tmp.fileno())
            if new:
                os.link(stage, path)  # Never overwrite an existing content-addressed file.
            else:
                os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def load_index(folder):
    index = folder / "index.json"
    if not index.exists():
        require(not any(folder.glob("*.csv.gz")), "有資料檔但索引遺失，請先還原")
        return {}
    require(not index.is_symlink() and index.stat().st_size <= 6*MiB, "索引異常")
    doc = json.loads(index.read_bytes())
    require(set(doc) == {"Notice", "Items"} and doc["Notice"] == NOTICE
            and type(doc["Items"]) is list and len(doc["Items"]) <= 10000, "索引格式或授權不符")
    out = {}
    fields = set("Date Part Start Month Count Volume SHA RawSHA Verify At".split())
    for row in doc["Items"]:
        require(set(row) == fields, "索引欄位錯誤")
        d = date.fromisoformat(row["Date"])
        key = row["Date"], row["Part"]
        require(d.isoformat() == row["Date"] and is_open(d) and row["Month"] == front(d)[0]
                and key not in out and key[1] in ("day", "night"), "索引日期、近月或盤別錯誤")
        start = d if key[1] == "day" else adjacent(d, -1)
        require(row["Start"] == start.isoformat() and
                (row["Verify"] == MATCH or (key[1] == "night" and row["Verify"] == PENDING)),
                "開盤日或核對狀態錯誤")
        require(type(row["Count"]) is int and type(row["Volume"]) is int
                and 1000 <= row["Count"] <= 2000000 and row["Count"] <= row["Volume"] <= 2147483647
                and all(re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("SHA", "RawSHA"))
                and datetime.fromisoformat(row["At"]).utcoffset() == timedelta(hours=8), "索引筆數、版本或時間錯誤")
        out[key] = row
    return out


def check_blob(path, row, deep=False):
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 32*MiB, "盤別檔案缺失或異常")
    with gzip.open(path, "rb") as stream:
        data = stream.read(100*MiB)
    require(len(data) < 100*MiB and sha(data) == row["SHA"], "盤別檔案雜湊不符")
    if deep:
        parts = scan(data)
        p = parts.get(row["Part"])
        require(len(parts) == 1 and p and all(row[k] == v for k, v in p.stats().items()), "盤別摘要不符")


def commit(folder, existing, parts, verified, source_sha, now):
    require(verified in (MATCH, PENDING), "需同日鉅額明細")
    rows = existing.copy()
    blobs = {}
    for kind, part in parts.items():
        require(verified == MATCH or kind == "night", "日盤尚未核對")
        stats = part.stats()
        prior = rows.get(part.key)
        if prior:
            require(all(prior[k] == v for k, v in stats.items()), "同盤內容有異，已保留原盤")
        if not prior or (prior["Verify"] == PENDING and verified == MATCH):
            rows[part.key] = dict(**stats, Verify=verified, RawSHA=source_sha,
                                  At=now.astimezone(TZ).isoformat(timespec="seconds"))
        blobs[stats["SHA"]] = part.data
    ordered = [rows[k] for k in sorted(rows, key=lambda k: (k[0], k[1] == "day"))]
    manifest = json.dumps(dict(Notice=NOTICE, Items=ordered), ensure_ascii=False, separators=(",", ":")).encode()
    require(len(rows) <= 10000 and len(manifest) <= 6*MiB, "索引超出容量限制")
    for row in ordered:
        path = folder / (row["SHA"] + ".csv.gz")
        if row["SHA"] in blobs:
            if not path.exists():
                payload = gzip.compress(blobs[row["SHA"]], compresslevel=6, mtime=0)
                require(len(payload) <= 32*MiB, "壓縮檔過大")
                atomic(path, payload, new=True)
            check_blob(path, row)
        else:
            require(path.is_file() and not path.is_symlink(), "其他盤別缺檔，請先還原")
    if existing != rows:
        atomic(folder / "index.json", manifest)
    for p in parts.values():
        print(*p.key, p.month, f"{p.count} 筆，{p.volume} 口，{rows[p.key]['Verify']}")


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def deadline(status, retry, now):
    wait = 86400 if status in (401, 403, 200) else 1800 if status == 429 else 1200
    until = now + wait
    if retry:
        try:
            t = now + int(retry) if retry.isdecimal() else parsedate_to_datetime(retry).timestamp()
            until = max(until, t)
        except (TypeError, ValueError, OverflowError):
            pass
    return math.ceil(until)


def fetch(endpoint, pause):
    maximum = LIMIT[endpoint]
    req = urllib.request.Request(API + endpoint, headers={
        "Accept": "text/csv", "Accept-Encoding": "identity", "User-Agent": "TX-OpenData-Collector/1.0"})
    try:
        response = urllib.request.build_opener(Direct()).open(req, timeout=60)
    except urllib.error.HTTPError as err:
        response = err
    with response:
        status = response.status
        h = response.headers
        if status == 200 and "html" not in h.get("Content-Type", "").lower() and h.get("cf-mitigated") != "challenge":
            size = int(h.get("Content-Length", "-1"))
            require(size <= maximum, "來源檔案過大")
            data = response.read(maximum + 1)
            if not data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
                require(0 < len(data) <= maximum and size in (-1, len(data)), "來源檔案不完整")
                return data
        until = deadline(status, h.get("Retry-After"), time.time())
        atomic(pause, f"{until}\n".encode("ascii"))
        msg = "收到驗證頁" if status == 200 else f"HTTP {status}"
        raise OSError(f"{msg}，暫停至 {datetime.fromtimestamp(until, TZ).isoformat()}")


def expected(now):
    local = now.astimezone(TZ)
    d = local.date()
    if local.hour >= 16:
        return (d.isoformat(), "day") if is_open(d) else None
    if local.hour >= 5:
        start = d - timedelta(days=1)
        if is_open(start):
            return (adjacent(start).isoformat(), "night")
    return None


def run(root, *, scheduled=False, raw=None, report=None, blocks=None, check=False, now=None):
    now = now or datetime.now(TZ)
    folder = root / "feed"
    pause = root / ".pause-until"
    require(not folder.is_symlink() and not pause.is_symlink(), "資料夾或冷卻設定有誤")
    if not check:
        folder.mkdir(exist_ok=True, parents=True)
    require(not check or (folder / "index.json").is_file(), "找不到索引")
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing = load_index(folder)
        if check:
            for row in existing.values():
                check_blob(folder / (row["SHA"] + ".csv.gz"), row, deep=True)
            print(f"已核對 {len(existing)} 盤")
            return
        target = expected(now) if scheduled else None
        if scheduled and (target is None or target in existing):
            print("目前沒有待收的新盤")
            return
        if raw is None:
            until = int(pause.read_text("ascii")) if pause.exists() else 0
            if until > now.timestamp():
                print("暫停連線至", datetime.fromtimestamp(until, TZ).isoformat())
                return
            raw = fetch("TimeAndSalesData", pause)
            parts = scan(raw)
            try:
                report = fetch("DailyMarketReportFut", pause)
            except OSError:
                if set(parts) == {"night"}:
                    commit(folder, existing, parts, verify(parts), sha(raw), now)
                raise
            result = verify(parts, report)
            if result is None:
                result = verify(parts, report, fetch("BlockTrade", pause))
        else:
            parts = scan(raw)
            result = verify(parts, report, blocks)
        commit(folder, existing, parts, result, sha(raw), now)
        if target and target not in [p.key for p in parts.values()]:
            raise ValueError(f"尚未取得預期盤別 {target}，等待下次排程")
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scheduled", action="store_true", help="只收目前待補的盤別")
    mode.add_argument("--raw", type=Path, help="離線載入已保存的期交所 OpenAPI 原檔")
    mode.add_argument("--check", action="store_true", help="離線檢查現有索引及所有盤別檔")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--blocks", type=Path)
    args = parser.parse_args()
    if (args.report and not args.raw) or (args.blocks and not args.report):
        parser.error("--blocks 須搭配 --report，--report 須搭配 --raw")
    try:
        run(args.root, scheduled=args.scheduled, check=args.check,
            raw=args.raw and args.raw.read_bytes(), report=args.report and args.report.read_bytes(),
            blocks=args.blocks and args.blocks.read_bytes())
    except (OSError, ValueError, TypeError, KeyError, EOFError) as exc:
        sys.exit(f"收檔未完成，{exc}")
