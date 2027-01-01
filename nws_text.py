#!/usr/bin/env python3
"""
The official text behind the Coast Guard's weather broadcasts.

Coast Guard sectors read National Weather Service marine products over the
working channel: marine warnings, surf and coastal flood messages, special
marine warnings, weather statements, the coastal waters forecast and severe
weather watches. What the
decoder makes of them is often rough. The same text is public, so this module
downloads it and works out which one was being read.

Each section of a broadcast says when its text was last updated, and that time
is what ties it to one product. Nothing is paired on resemblance alone:

  * the issue time must be heard, with a date or an AM/PM, and must belong to
    exactly one product that was already out when the broadcast aired;
  * the office must not be a different one from the one named;
  * the words, and the hours the warnings run to, must be that product's;
  * no other version may fit better.

A tornado or severe thunderstorm watch is read without an issue time, but has a
number. There the kind, the number and the hour it runs to must be right, and
the version is the one whose areas were read.

Anything less is left alone. Transcripts are never changed.

webui.py runs Service in a background thread. Without internet nothing is
downloaded and nothing is paired; the log works as it always did.

    python nws_text.py --check      download once and say what pairs, storing
                                    nothing
"""
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

JOIN_S = 10.0           # parts of one broadcast: 2 to 4 s apart. Others: 30 s up
LOOKBACK = timedelta(hours=60)
MIN_LEN = 30            # words of it heard
MIN_WORDS = 0.55        # of the word pairs heard, also in the product
MIN_WORDS_H = 0.50      # enough when at least six hours were read and nearly all agree
MIN_HOURS = 0.75        # of the hours read out, also in the product
MIN_HOURS_N = 2
HOURS = ("MWW", "CFW")          # the kinds that give hours for every zone
REPLACED = ("MWW", "CFW", "CWF", "WCN")        # a new one takes the place of the last
LATE = timedelta(minutes=15)    # before a superseded text counts as out of date
KINDS = {"MWW": "Marine warnings", "CFW": "Surf and coastal flood",
         "SMW": "Special marine warning", "MWS": "Marine weather statement",
         "CWF": "Coastal waters forecast", "WCN": "Severe weather watch"}
TZ = {"AKST": -9, "AKDT": -8, "HST": -10, "PST": -8, "PDT": -7, "MST": -7,
      "MDT": -6, "CST": -6, "CDT": -5, "EST": -5, "EDT": -4}

ISSUED = re.compile(r"^(\d{3,4}) (AM|PM) ([A-Z]{3,4}) \w{3} (\w{3}) +(\d{1,2}) (\d{4})\s*$", re.M)
HEAD = re.compile(r"^(\w{6}) (K\w{3}) (\d{6})(?: (\w{3}))?\s*$", re.M)


def parse_products(blob):
    """Every product in a download: dicts with id, pil, issued (UTC), text."""
    out = []
    for p in re.split(r"[\001\003]", blob):
        h, t = HEAD.search(p), ISSUED.search(p)
        if not h or not t:
            continue
        pil = p[h.end():].strip().split("\n", 1)[0].strip()
        hm, ap, tz, mon, day, yr = t.groups()
        if pil[:3] not in KINDS or tz not in TZ:
            continue
        loc = datetime.strptime("%s %s %s %s %s" % (hm.zfill(4), ap, mon, day, yr), "%I%M %p %b %d %Y")
        utc = (loc - timedelta(hours=TZ[tz])).replace(tzinfo=timezone.utc)
        body = p[h.end():].strip("\n")
        pid = "%s-%s" % (pil, utc.strftime("%Y%m%d%H%M"))
        text = body[len(pil):].strip()
        twins = [x for x in out if x["id"][:19] == pid]
        if any(x["text"] == text for x in twins):
            continue                    # sent twice
        if twins:                       # two warnings in one minute
            pid += chr(ord("a") + len(twins))
        out.append({"id": pid, "pil": pil, "issued": utc,
                    "local": loc, "text": text,
                    "wmo": "%s-%s" % (h.group(2), h.group(1))})
    return {x["id"]: x for x in out}


_VTEC = re.compile(r"/O\.(\w{3})\.K\w{3}\.\w\w\.\w\.\d{4}\.\w+Z-(\d{6}T\d{4})Z/")


def ends(text):
    """When the last warning in a product runs out (UTC), or None if it does
    not say. A cancelled one has no say in it."""
    t = [m.group(2) for m in _VTEC.finditer(text) if m.group(1) not in ("CAN", "EXP", "UPG")]
    if not t or any(x.startswith("000000") for x in t):
        return None
    return datetime.strptime(max(t), "%y%m%dT%H%M").replace(tzinfo=timezone.utc)


def in_force(text):
    """A watch notice without the areas it cancels; None if it cancels them all."""
    segs = text.split("$$")
    keep = [x for x in segs if not re.search(r"/O\.(?:CAN|EXP)\.", x) or re.search(r"/O\.(?:NEW|CON|EXA|EXB|EXT)\.", x)]
    return "$$".join(keep) if any("/O." in x for x in keep) else None


_WATCH = re.compile(r"\b(tornado|severe thunderstorm) watch (?:number )?(\d{1,4})\b", re.I)


# ---- both sides in the same words ------------------------------------------
_ONES = dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
                 " fifteen sixteen seventeen eighteen nineteen".split(), range(20)))
_TENS = dict(zip("twenty thirty forty fifty sixty".split(), range(20, 70, 10)))
_SAME = {"kt": "knots", "kts": "knots", "ft": "feet", "foot": "feet", "nm": "nautical miles", "pt": "point",
         "ca": "california", "seawater": "sea water", "waterspouts": "water spouts", "islands": "island",
         "winds": "wind", "nw": "northwest", "sw": "southwest", "ne": "northeast", "se": "southeast",
         "n": "north", "s": "south", "e": "east", "w": "west", "gusts": "gust", "pdt": "pst", "thunderstorms": "thunderstorm"}


def words(text):
    t = text.lower().replace("\u2019", "'")
    t = re.sub(r"\b([ap])\.? ?m\b\.?", r"\1m", t)
    t = re.sub(r"pacific (?:standard|daylight) time", "pst", t)
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", t)
    t = re.sub(r"(?:\b12 )?\b(noon|midnight)\b", lambda m: "12 pm" if m.group(1) == "noon" else "12 am", t)
    out = []
    for w in re.findall(r"[a-z]+|\d+", t):
        if w in _ONES:
            w = str(_ONES[w])
        elif w in _TENS:
            w = str(_TENS[w])
        out += _SAME.get(w, w).split()
    # "thirty" "five" -> 35
    i, res = 0, []
    while i < len(out):
        if (out[i] in ("20", "30", "40", "50") and i + 1 < len(out) and out[i + 1].isdigit()
                and len(out[i + 1]) == 1 and out[i + 1] != "0" and re.search(r"\b(?:twenty|thirty|forty|fifty)\b", t)):
            res.append(str(int(out[i]) + int(out[i + 1]))); i += 2
        else:
            res.append(out[i]); i += 1
    return res


def pairs(w):
    return set(zip(w, w[1:]))


_FACT = re.compile(r"\b(\d{1,2}) ([ap]m)(?: pst)?(?: (monday|tuesday|wednesday|thursday|friday|saturday|sunday"
                   r"|this morning|this afternoon|this evening|tonight))?")


def facts(w):
    """The hours a warning runs from or to: '9 pm saturday'."""
    return [(m.group(1), m.group(2), m.group(3)) for m in _FACT.finditer(" ".join(w))]


# ---- issue times heard -----------------------------------------------------
_CLOCK = re.compile(
    r"(?<![\d.:-])(?:(\d{1,2})[:.](\d\d)|(\d{3,4})|(\d)-(\d)-(\d)(?:-(\d))?|(\d{1,2}) (?:oh|o|0|to) (\d))"
    r"(?![\d:]|-\d)(?: ?,?(?: ?([ap])\.? ?m\b)?)?", re.I)


def clocks(text):
    """[(position, hour, minute, 'AM'/'PM'/None, day or None)] for each time heard."""
    t = re.sub(r"\b(%s)\b" % "|".join(_ONES), lambda m: str(_ONES[m.group(1).lower()]), text, flags=re.I)
    # Positions must stay those of the text given, so map back by proportion of
    # words; only order and nearness matter.
    out = []
    for m in _CLOCK.finditer(t):
        a = m.groups()
        if a[0]:
            h, mi = int(a[0]), int(a[1])
        elif a[2]:
            h, mi = int(a[2][:-2]), int(a[2][-2:])
        elif a[3]:
            d = a[3] + a[4] + a[5] + (a[6] or "")
            h, mi = int(d[:-2]), int(d[-2:])
        else:
            h, mi = int(a[7]), int(a[8])
        if not (1 <= h <= 12 and mi < 60):
            continue
        near = t[m.end():m.end() + 90]
        d = re.search(r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)"
                      r" (\d{1,2})(?:st|nd|rd|th)?\b", near, re.I)
        out.append((m.start(), h, mi, a[9].upper() + "M" if a[9] else None, int(d.group(1)) if d else None))
    return t, out


def _extent(w, body):
    """How many of the words w belong to body: up to where the two part ways."""
    best = run = 0.0
    end = 0
    for i, pr in enumerate(zip(w, w[1:])):
        run += .6 if pr in body else -.4
        if run > best:
            best, end = run, i + 2
    return end


def _score(sec, p):
    """(share of word pairs, hours agreeing, hours heard) of a section against p."""
    sp, bw = pairs(sec), p["words"]
    sf = facts(sec)
    bf = set(facts(bw))
    loose = {x[:2] for x in bf}
    good = sum(1 for x in sf if x in bf or (x[2] is None and x[:2] in loose))
    return len(sp & p["pairs"]) / max(1, len(sp)), good, len(sf)


def _prepare(p):
    if "pairs" not in p:
        t = p["text"]
        p["watch"] = None
        if p["pil"][:3] == "WCN":
            m = _WATCH.search(re.sub(r"\s+", " ", t))
            p["watch"] = (m.group(1).lower(), int(m.group(2))) if m else None
            t = in_force(t) or ""
        p["ends"] = ends(t)
        p["words"] = words(t)
        p["pairs"] = pairs(p["words"])
        m = re.search(r"^National Weather Service (.+?)(?: [A-Z]{2})?$", p["text"], re.M | re.I)
        p["places"] = [w for w in re.findall(r"[a-z]+", (m.group(1) if m else "").lower())
                       if len(w) >= 5]
    return p


_INTRO = re.compile(r"(?:^|[.?!\n] *)(?=(?:for|four|more|special|urgent|small|high|coastal|marine)\b)", re.I)


def _watches(text, recent, stamps, notes):
    """stamps, with each numbered watch that was read put in its place."""
    done = set()
    for m in _WATCH.finditer(text):
        what = (m.group(1).lower(), int(m.group(2)))
        if what in done:
            continue
        done.add(what)
        same = [p for p in recent if p["watch"] == what and p["words"]]
        if not same:
            notes.append("%s watch %d heard, but no such text" % what)
            continue
        after = [pos for pos, _ in stamps if pos > m.start()]
        sec = words(text[m.start():min(after) if after else len(text)])
        # Every version has the number. The one that was read covers the same
        # areas; between two that do, the later.
        def fit(p):
            part = sec[:_extent(sec, p["pairs"])]
            return len(pairs(part) & p["pairs"])
        best = max(fit(p) for p in same)
        stamps = stamps + [(m.start(), max((p for p in same if fit(p) >= .96 * best), key=lambda p: p["issued"]))]
    return sorted(stamps, key=lambda x: x[0])


def match(parts, products):
    """parts: [(key, aired UTC, text)] of one broadcast, in order.

    Returns (found, notes): found lists {id, keys, words, hours, newer, ended}, notes the
    reason each issue time that was heard was not used.
    """
    aired = parts[0][1]
    text, span = "", []
    for key, _, tx in parts:
        tx, _ = clocks(tx or "")            # numbers as digits; positions are of this
        span.append((len(text), len(text) + len(tx), key))
        text += tx + " \n "
    _, heard = clocks(text)
    low = text.lower()
    recent = [_prepare(p) for p in products.values()
              if aired - LOOKBACK <= p["issued"] <= aired]
    # A broadcast that names one office and not the other is not reading the
    # other one's text.
    named = {p["pil"][3:] for p in recent if any(w in low for w in p["places"])}
    if named:
        recent = [p for p in recent if p["pil"][3:] in named]
    stamps, notes = [], []
    for pos, h, mi, ap, day in heard:
        hit = [p for p in recent if not p["watch"] and (p["local"].hour % 12 or 12) == h and p["local"].minute == mi]
        if not hit:
            continue
        ok = [p for p in hit if (ap is None or p["local"].strftime("%p") == ap)
              and (day is None or p["local"].day == day)]
        if len(ok) != 1 or (ap is None and day is None):
            notes.append("%d:%02d heard, but %s" % (h, mi, "the day or AM/PM disagrees" if not ok
                         else "no day or AM/PM with it" if len(ok) == 1 else "%d texts fit" % len(ok)))
            continue
        if not stamps or stamps[-1][1] is not ok[0]:    # a warning repeats its own time
            stamps.append((pos, ok[0]))
    stamps = _watches(text, recent, stamps, notes)

    def intro(pos):
        back = max(0, pos - 260)
        m = list(_INTRO.finditer(text[back:pos]))
        return back + m[-1].end() if m else back

    found = []
    for i, (pos, p) in enumerate(stamps):
        b = len(text)
        if i + 1 < len(stamps):
            b = stamps[i + 1][0] if stamps[i + 1][1]["watch"] else intro(stamps[i + 1][0])
        a = pos if p["watch"] else 0 if i == 0 and pos < 1200 else intro(pos)
        toks = [(m.start(), m.end()) for m in re.finditer(r"\S+", text[pos:b])]
        # Where the official text stops being what is read, the section stops.
        full = words(text[pos:b])
        n = _extent(full, p["pairs"])
        if toks and full:
            b = pos + toks[min(len(toks) - 1, int(round(len(toks) * n / len(full))))][1] if n else pos
        sec = full[:n]
        score, good, total = _score(sec, p)
        need = p["pil"][:3] in HOURS or p["watch"]
        why = None
        if len(sec) < MIN_LEN:
            why = "too little of it heard (%d words)" % len(sec)
        elif score < MIN_WORDS and not (score >= MIN_WORDS_H and good >= 6 and good >= .9 * total):
            why = "the words differ (%.2f)" % score
        elif need and (total < (1 if p["watch"] else MIN_HOURS_N) or good < MIN_HOURS * total):
            why = "the hours differ (%d of %d agree)" % (good, total)
        else:
            for q in recent:
                if q is not p and not (p["watch"] and p["watch"] == q["watch"]):
                    s2, g2, _ = _score(sec, q)
                    if s2 > score + .04 or (q["pil"] == p["pil"] and g2 > good and s2 > score - .04):
                        why = "%s fits better" % q["id"]
        if why:
            notes.append("%s: %s" % (p["id"], why))
            continue
        newer = [q for q in recent if p["pil"][:3] in REPLACED and q["pil"] == p["pil"] and q["watch"] == p["watch"] and q["issued"] > p["issued"]
                 and q["issued"] <= aired - LATE]
        found.append({"id": p["id"], "keys": [k for s, e, k in span if min(e, b) - max(s, a) > 60],
                      "words": round(score, 2), "hours": [good, total],
                      "ended": p["ends"].isoformat() if p["ends"] and p["ends"] <= aired else None,
                      "newer": max(newer, key=lambda q: q["issued"])["id"] if newer else None})
    return found, notes


def briefings(msgs):
    """msgs: [(key, start epoch, duration, text)] on one channel, in order."""
    out, end = [], None
    for m in msgs:
        if end is not None and m[1] - end < JOIN_S:
            out[-1].append(m)
        else:
            out.append([m])
        end = m[1] + (m[2] or 0)
    return out


# ---- a version for people --------------------------------------------------
_CODE = re.compile(r"^(?:[A-Z]{2}[CZ]\d{3}\S*-|[\d>-]*-?\d{6}-|/[OEXT0-9]\S*\.\S*/|&&|\$\$|LAT\.\.\.LON.*|TIME\.\.\.MOT.*"
                   r"|[\d ]{9,})$")
_INITIALS = re.compile(r"^[A-Z]{2,4}(?:/[A-Z]{2,4})*$")


def readable(text):
    """The product without its routing codes, each paragraph on one line."""
    out, para = [], []

    def flush():
        if para:
            out.append(re.sub(r"\s+", " ", " ".join(para)).strip())
            del para[:]

    cut = text.rfind("$$")              # the forecaster's initials follow it
    first = ISSUED.search(text)
    mixed = not text.isupper()          # in capitals, a county can look like initials
    stamps = 0
    for raw in (text[:cut] if cut > 0 else text).split("\n"):
        ln = raw.strip()
        if not ln or _CODE.match(ln) or (mixed and _INITIALS.match(ln)):
            flush()
            continue
        if ISSUED.match(ln):
            stamps += 1
            if stamps > 1 and first and ln == first.group(0).strip():
                flush()                 # every zone repeats it
                continue
        # Lines that begin something of their own.
        if (ISSUED.match(ln) or ln.startswith(("* ", "...", ".", "National Weather Service ", "NATIONAL WEATHER SERVICE "))
                or re.match(r"^(HAZARD|SOURCE|IMPACT|WATERSPOUT|MAX )", ln)
                or (para and para[-1].endswith("-") and not raw.startswith(" ") and ln.endswith("-"))):
            if not (para and para[0].startswith("...") and not para[-1].endswith("...")):
                flush()
        para.append(ln)
        if ISSUED.match(ln):
            flush()
    flush()
    return "\n\n".join(x.rstrip("-") if x.endswith("-") and not x.startswith("*") else x for x in out)


# ---- the download and what it was paired with ------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS product (
    id TEXT PRIMARY KEY, pil TEXT, issued TEXT, local TEXT, wmo TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS pairing (
    started_at TEXT, channel TEXT, product TEXT, newer TEXT,
    words REAL, hours_ok INTEGER, hours_n INTEGER, ended TEXT,
    PRIMARY KEY (started_at, channel, product));
"""
URL = "https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py"
PAGE = "https://mesonet.agron.iastate.edu/p.php?pid="
AGENT = "marine-radio-log (github.com/mikedowney/marine-radio-log)"
log = logging.getLogger("nws")


def fetch(offices, since, until=None, timeout=60):
    """Products of every kind from these offices, issued after `since` (UTC)."""
    until = until or datetime.now(timezone.utc) + timedelta(minutes=10)
    q = {"pil": ",".join(k + o for o in offices for k in KINDS), "fmt": "text", "limit": "999",
         "sdate": since.strftime("%Y-%m-%dT%H:%MZ"), "edate": until.strftime("%Y-%m-%dT%H:%MZ")}
    req = urllib.request.Request(URL + "?" + urllib.parse.urlencode(q, safe=",:"), headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return parse_products(r.read(8_000_000).decode("latin-1"))


def _utc(iso):
    t = datetime.fromisoformat(iso)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class Service:
    """Downloads the texts and pairs them with what was heard."""

    FETCH_S = 300           # between downloads
    LOOK_S = 20             # between looks at the log
    FIRST = timedelta(hours=72)     # how far back to go the first time
    KEEP = timedelta(days=10)       # a text nothing was paired with

    def __init__(self, db_path, offices, channels=("22A",)):
        self.db = db_path
        self.path = os.path.join(os.path.dirname(os.path.abspath(db_path)), "nws.db")
        self.offices = [o.strip().upper() for o in offices if re.fullmatch(r"\s*[A-Za-z]{3}\s*", str(o))]
        self.channels = [str(c).strip().upper() for c in channels]
        self.products, self._done = {}, {}
        self._cache = (None, {})
        self._lock = threading.Lock()
        self.error, self._fresh = None, True
        with self._rw() as c:
            c.executescript(SCHEMA)
            if "ended" not in [r["name"] for r in c.execute("PRAGMA table_info(pairing)")]:
                c.execute("ALTER TABLE pairing ADD COLUMN ended TEXT")
            floor = (datetime.now(timezone.utc) - self.FIRST - LOOKBACK).isoformat()
            for r in c.execute("SELECT * FROM product WHERE issued >= ?", (floor,)):
                self.products[r["id"]] = self._row(r)
        c.close()

    @staticmethod
    def _row(r):
        return {"id": r["id"], "pil": r["pil"], "issued": _utc(r["issued"]), "wmo": r["wmo"],
                "local": datetime.fromisoformat(r["local"]), "text": r["text"]}

    def _rw(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def start(self):
        threading.Thread(target=self._run, name="nws", daemon=True).start()

    def _run(self):
        next_fetch = 0.0
        while True:
            try:
                if time.monotonic() >= next_fetch:
                    next_fetch = time.monotonic() + self.FETCH_S
                    self.download()
                self.pair()
            except Exception as e:                      # noqa: BLE001
                log.warning("nws: %s", e)
            time.sleep(self.LOOK_S)

    def download(self):
        now = datetime.now(timezone.utc)
        # All of it once after a start: a kind of text may be new to this version.
        last = None if self._fresh else max((p["issued"] for p in self.products.values()), default=None)
        # Six hours of overlap: a text can reach the archive late.
        since = max(now - self.FIRST - LOOKBACK, last - timedelta(hours=6)) if last else now - self.FIRST - LOOKBACK
        try:
            got = fetch(self.offices, since)
        except Exception as e:                          # noqa: BLE001
            if self.error is None:
                log.warning("nws: cannot download the official texts (%s); trying again every %d minutes",
                            e, self.FETCH_S // 60)
            self.error = str(e)
            return 0
        if self.error is not None:
            log.info("nws: downloading again")
        self.error, self._fresh = None, False
        new = [p for k, p in got.items() if k not in self.products]
        if new:
            c = self._rw()
            with c:
                c.executemany("INSERT OR IGNORE INTO product VALUES (?,?,?,?,?,?)",
                              [(p["id"], p["pil"], p["issued"].isoformat(), p["local"].isoformat(), p["wmo"], p["text"])
                               for p in new])
                c.execute("DELETE FROM product WHERE issued < ? AND id NOT IN (SELECT product FROM pairing)"
                          " AND id NOT IN (SELECT newer FROM pairing WHERE newer IS NOT NULL)",
                          ((now - self.KEEP).isoformat(),))
            c.close()
            for p in new:
                self.products[p["id"]] = p
            log.info("nws: %d new text(s), latest %s", len(new), max(new, key=lambda p: p["issued"])["id"])
        for k in [k for k, p in self.products.items() if p["issued"] < now - self.FIRST - LOOKBACK]:
            del self.products[k]
        return len(new)

    def _heard(self, since):
        """{channel: [(started_at, epoch, duration, text)]}, oldest first."""
        c = sqlite3.connect("file:%s?mode=ro" % self.db, uri=True, timeout=5)
        try:
            corr = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='corrections'").fetchone()
            rows = c.execute(
                "SELECT m.started_at, m.channel, m.duration_s, %s FROM messages m %s"
                " WHERE m.started_at >= ? AND (%s) ORDER BY m.started_at" % (
                    "COALESCE(k.text, m.transcript)" if corr else "m.transcript",
                    "LEFT JOIN corrections k ON k.started_at = m.started_at AND k.channel = m.channel" if corr else "",
                    " OR ".join("m.channel LIKE ?" for _ in self.channels) or "0"),
                [since.isoformat()] + ["Ch%s %%" % ch for ch in self.channels]).fetchall()
        finally:
            c.close()
        out = {}
        for s, ch, d, t in rows:
            out.setdefault(ch, []).append((s, _utc(s).timestamp(), d, t or ""))
        return out

    def pair(self, store=True):
        """Pair anything new, or anything whose words or texts have changed."""
        since = datetime.now(timezone.utc) - self.FIRST
        seen, results = {}, []
        # Reading a little further back than is paired: a broadcast half out of
        # the window must be skipped, not judged on the half that is left.
        for ch, msgs in self._heard(since - timedelta(minutes=30)).items():
            for b in briefings(msgs):
                aired = _utc(b[0][0])
                if aired < since:
                    continue
                stock = sorted(k for k, p in self.products.items() if aired - LOOKBACK <= p["issued"] <= aired)
                sig = hashlib.sha1(repr((b, stock)).encode()).hexdigest()
                key = (ch, b[0][0])
                seen[key] = sig
                if self._done.get(key) == sig:
                    continue
                found, notes = match([(m[0], aired, m[3]) for m in b], self.products)
                results.append((ch, b, found, notes))
                if not store:
                    continue
                c = self._rw()
                with c:
                    c.executemany("DELETE FROM pairing WHERE started_at=? AND channel=?", [(m[0], ch) for m in b])
                    c.executemany("INSERT OR REPLACE INTO pairing (started_at, channel, product, newer, words,"
                                  " hours_ok, hours_n, ended) VALUES (?,?,?,?,?,?,?,?)",
                                  [(k, ch, f["id"], f["newer"], f["words"], f["hours"][0], f["hours"][1], f["ended"])
                                   for f in found for k in f["keys"]])
                c.close()
        self._done = seen
        if store and results:
            n = sum(1 for r in results if r[2])
            if n:
                log.info("nws: %d broadcast(s) paired with an official text", n)
        return results

    # -- what the pages ask for
    def _ro(self):
        c = sqlite3.connect("file:%s?mode=ro" % self.path, uri=True, timeout=3)
        c.row_factory = sqlite3.Row
        return c

    def tags(self):
        """{(started_at, channel): [{id, kind, office, issued, newer, newer_at}]}"""
        with self._lock:
            at, data = self._cache
            if at is not None and time.monotonic() - at < 5:
                return data
            data = {}
            try:
                c = self._ro()
                rows = c.execute(
                    "SELECT a.started_at, a.channel, p.id, p.pil, p.issued, a.newer, a.ended, n.issued AS newer_at"
                    "  FROM pairing a JOIN product p ON p.id = a.product"
                    "  LEFT JOIN product n ON n.id = a.newer ORDER BY p.issued").fetchall()
                c.close()
                order = list(KINDS)
                for r in sorted(rows, key=lambda r: order.index(r["pil"][:3])):
                    d = {"id": r["id"], "kind": KINDS[r["pil"][:3]], "issued": _utc(r["issued"]).timestamp()}
                    if r["newer"] and r["newer_at"]:
                        d["newer"], d["newer_at"] = r["newer"], _utc(r["newer_at"]).timestamp()
                    if r["ended"]:
                        d["ended"] = _utc(r["ended"]).timestamp()
                    data.setdefault((r["started_at"], r["channel"]), []).append(d)
            except sqlite3.Error as e:
                log.warning("nws: %s", e)
            self._cache = (time.monotonic(), data)
            return data

    def texts(self, ids):
        """The products named, in the order given, laid out for reading."""
        ids = [i for i in ids if re.fullmatch(r"[A-Z0-9]{6}-\d{12}[b-z]?", i)][:12]
        if not ids:
            return []
        c = self._ro()
        try:
            got = {r["id"]: self._row(r) for r in
                   c.execute("SELECT * FROM product WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}
        finally:
            c.close()
        out = []
        for i in ids:
            p = got.get(i)
            if p:
                m = re.search(r"^National Weather Service (.+)$", p["text"], re.M | re.I)
                out.append({"id": i, "kind": KINDS[p["pil"][:3]], "office": m.group(1).strip() if m else p["pil"][3:],
                            "issued": p["issued"].timestamp(), "text": readable(p["text"]),
                            "url": PAGE + "%s-%s-%s" % (p["issued"].strftime("%Y%m%d%H%M"), p["wmo"], p["pil"])})
        return out


def main():
    import argparse
    import watchkeeper as wk
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", required=True)
    ap.add_argument("--offices", default="LOX,SGX")
    a = ap.parse_args()
    cfg = wk.find_config(None)
    if cfg:
        wk.load_config(cfg)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        s = Service(wk.DB_PATH, a.offices.split(","))
        s.path = os.path.join(d, "nws.db")
        c = s._rw(); c.executescript(SCHEMA); c.close()
        print("%d text(s) downloaded%s" % (s.download(), " -- " + s.error if s.error else ""))
        for ch, b, found, notes in s.pair(store=False):
            if found or notes:
                print("%s  %d part(s)  %s%s" % (_utc(b[0][0]).astimezone().strftime("%a %H:%M"), len(b),
                      ", ".join(f["id"] + (" (replaced by %s)" % f["newer"] if f["newer"] else "")
                                + (" (ended %s)" % _utc(f["ended"]).astimezone().strftime("%H:%M") if f["ended"] else "") for f in found) or "-",
                      "   not used: " + "; ".join(notes) if notes else ""))


if __name__ == "__main__":
    main()
