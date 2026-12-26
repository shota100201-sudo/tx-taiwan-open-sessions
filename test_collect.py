"""Offline tests with generated quotes. No exchange files or network required."""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import urllib.error

import collect as c


def sample(kind):
    # A closed Friday separates the opening of this session and its trading date.
    night = kind == "night"
    start = datetime(2026, 12, 24, 15) if night else datetime(2026, 12, 28, 8, 45)
    lines = []
    for i in range(1001):
        stamp = start + timedelta(seconds=round((50400 if night else 18000)*i/1000))
        lines.append(f"{stamp:%Y%m%d},TX,202701,{stamp:%H%M%S},{30000+i%5},4,,, \r\n")
    lines.append(f"{start:%Y%m%d},TX,202701/202702,{start:%H%M%S},-10,8,30000,29990, \r\n")
    lines.append(f"{start:%Y%m%d},TX,202702,{start:%H%M%S},29990,6,,, \r\n")
    return "".join(lines).encode()


HEAD = ("\ufeff"+c.HEADER+" \r\n").encode()
NIGHT = HEAD + sample("night")
FULL = NIGHT + sample("day")
REPORT = (c.REPORT+"\n20261228,TX,202701,盤後,2004,30000,30004,30000,30000\n"
          "20261228,TX,202701,一般,2007,30000,30004,30000,30000\n").encode()
BLOCK = (c.BLOCKS+"\n20261228,TX,202701,一般,3\n").encode()
NOW = datetime(2026, 12, 28, 17, 17, tzinfo=c.TZ)


class Collector(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.feed = self.root / "feed"
        self.index = self.feed / "index.json"
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_once(self, **kwargs):
        c.run(self.root, now=NOW, **kwargs)

    def test_calendar(self):
        for start, d, month, expiry in [
            ("2026-02-11", "2026-02-23", "202602", True),
            ("2026-12-16", "2026-12-17", "202701", False),
            ("2026-12-24", "2026-12-28", "202701", False),
            ("2026-12-31", "2027-01-04", "202701", False),
            ("2027-09-14", "2027-09-16", "202709", True),
        ]:
            day = c.adjacent(date.fromisoformat(start))
            self.assertEqual((day.isoformat(), *c.front(day)), (d, month, expiry))
        self.assertRaises(ValueError, c.adjacent, date(2027, 12, 30))
        self.assertEqual(c.expected(datetime(2026, 12, 24, 22, 47, tzinfo=timezone.utc)), ("2026-12-28", "night"))
        self.assertIsNone(c.expected(datetime(2026, 12, 25, 17, 17, tzinfo=c.TZ)))

    def test_upgrade_repeat_and_restore_missing(self):
        self.run_once(raw=NIGHT, report=REPORT.replace(b"20261228", b"20261224"))
        first = json.loads(self.index.read_bytes())["Items"][0]
        self.assertEqual(first["Verify"], c.PENDING)
        self.assertEqual(first["Count"], 1001)
        self.assertEqual(first["Volume"], 2002)
        self.assertEqual(first["SHA"], c.sha(b"".join(NIGHT.splitlines(keepends=True)[:-2])))
        self.run_once(raw=FULL, report=REPORT, blocks=BLOCK)
        self.run_once(check=True)
        before = self.index.read_bytes()
        a, b = json.loads(before)["Items"]
        self.assertEqual([a["Part"], b["Part"]], ["night", "day"])
        self.assertEqual(a["SHA"], first["SHA"])
        self.assertEqual(a["RawSHA"], c.sha(FULL))
        self.assertEqual([a["Verify"], b["Verify"]], [c.MATCH]*2)
        (self.feed / (a["SHA"] + ".csv.gz")).unlink()
        self.assertRaises(ValueError, self.run_once, check=True)
        self.run_once(raw=NIGHT)
        self.run_once(check=True)
        self.assertEqual(before, self.index.read_bytes())

    def test_contradiction_preserves_original(self):
        self.run_once(raw=NIGHT)
        before = {p.name:p.read_bytes() for p in self.feed.iterdir()}
        changed = FULL.replace(b"30003,4,", b"30002,4,", 1)
        self.assertRaises(ValueError, self.run_once, raw=changed, report=REPORT, blocks=BLOCK)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.feed.iterdir()})

    def test_corrupt_index_and_blob(self):
        self.run_once(raw=NIGHT)
        next(self.feed.glob("*.csv.gz")).write_bytes(b"not gzip data")
        self.assertRaises(OSError, self.run_once, check=True)
        self.assertRaises(OSError, self.run_once, raw=NIGHT)
        self.index.write_bytes(b"{}")
        self.assertRaises(ValueError, self.run_once, raw=NIGHT)
        self.assertEqual(b"{}", self.index.read_bytes())

    def test_invalid_input(self):
        for raw in [FULL[:-1], FULL.replace(b",4,,,", b",3,,,", 1),
                    FULL.replace(b",8,30000", b",6,30000", 1), FULL.replace(b",-10,", b",10,", 1),
                    FULL.replace(b"20261225,", b"20261228,", 1), FULL.replace(b"150000", b"150060", 1),
                    FULL.replace(b"202701", b"202612", 1), FULL.replace(b"045920", b"150000", 1)[:-1]]:
            self.assertRaises(ValueError, c.scan, raw)
        for report, blocks in [(None,None), (REPORT,None),
                               (REPORT.replace(b"30004",b"30005"),BLOCK),
                               (REPORT.replace(b"2004",b"2003"),BLOCK),
                               (REPORT, BLOCK.replace(b"20261228",b"20261224")),
                               (REPORT, BLOCK.replace(b",3\n",b",1\n"))]:
            self.assertRaises(ValueError, self.run_once, raw=FULL, report=report, blocks=blocks)
        self.assertFalse(self.index.exists())

    def test_fetch_order_and_skip(self):
        with patch.object(c, "fetch", side_effect=[FULL,REPORT,BLOCK]) as remote:
            self.run_once(scheduled=True)
            self.run_once(scheduled=True)
            self.assertEqual([x.args[0] for x in remote.call_args_list], list(c.LIMIT))
        with patch.object(c, "fetch", side_effect=[NIGHT,REPORT]) as remote:
            self.run_once()
            self.assertEqual(remote.call_count, 2)

    def test_refusal_stops_and_persists(self):
        now = int(NOW.timestamp())
        for code, retry, gap in [(403,"1",86400), (429,"1",1800), (429,"7200",7200),
                                 (429,"Mon, 28 Dec 2026 13:17:00 GMT",14400)]:
            pause = self.root / ".pause-until"
            pause.unlink(missing_ok=True)
            denial = urllib.error.HTTPError(c.API, code, "blocked", {"Retry-After":retry}, io.BytesIO())
            with patch("time.time",return_value=now), patch("urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = denial
                self.assertRaises(OSError, self.run_once)
                self.assertEqual(int(pause.read_text()), now+gap)
                self.run_once()
                self.assertEqual(opener.return_value.open.call_count, 1)
                self.assertFalse(self.index.exists())

    def test_challenge_is_not_csv(self):
        reply = io.BytesIO(b"\xef\xbb\xbf  <html>please verify</html>")
        reply.status, reply.headers = 200, {}
        with patch("time.time",return_value=NOW.timestamp()), patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = reply
            self.assertRaises(OSError, self.run_once)
            self.assertEqual(int((self.root / ".pause-until").read_text()), NOW.timestamp()+86400)
            self.assertFalse(self.index.exists())


if __name__ == "__main__":
    unittest.main()
