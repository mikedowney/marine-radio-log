#!/usr/bin/env python3
"""NOAA chart squares, kept on this machine.

NOAA's chart server draws every square on request. Measured from the
receiver on 2026-12-26, one 256 px square took 14-23 s at zoom 10-13, and
the answer is marked not to be kept, so every browser waited for every
square every time. This module sits in between:

  * a square already held is served from disk at once;
  * one that is not is fetched from NOAA, served, and kept, so the map
    still works anywhere NOAA covers and fills in as it is used;
  * squares older than STALE_DAYS are fetched again in the background,
    so the charts do not quietly go out of date.

Two ready-made alternatives were tried and rejected for age: the NCDS
MBTiles for this coast are dated May 2024, and the pre-drawn NOAACharts
tile cache September 2023.

Requests are made for BLOCKS of squares -- one 2048 px picture cut into
64 -- because the server's cost is per request far more than per pixel.

    python3 chart_tiles.py seed --miles 150     fill the local area
    python3 chart_tiles.py status

Seeding can be stopped and restarted at any time; it skips what it has.
Charts are for awareness on a web page. Not for navigation.
"""
import argparse
import hashlib
import io
import math
import os
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

try:
    from PIL import Image
except ImportError:                       # one square at a time still works
    Image = None

DB = os.path.expanduser("~/watchkeeper/charts.db")
AIS_DB = os.path.expanduser("~/watchkeeper/ais.db")
MINZ, MAXZ = 8, 17
STALE_DAYS = 30
MIN_FREE = 5e9                  # stop keeping squares below this much disk
SHIFT = 20037508.342789244
PNG = b"\x89PNG\r\n\x1a\n"
EXPORT = ("https://gis.charttools.noaa.gov/arcgis/rest/services/MCS"
          "/NOAAChartDisplay/MapServer/exts/MaritimeChartService/MapServer"
          "/export")
UA = "marine-radio-log chart cache"

# Zoom -> how far out to seed, as a fraction of --miles. Zoomed-out levels
# are the slow ones and there are few of them; each closer level has four
# times the squares, so the ring tightens as it goes.
SEED = {8: 1, 9: 1, 10: 1, 11: 1, 12: 1, 13: 1, 14: 1,
        15: 1, 16: 0.4, 17: 1 / 6}


class ChartError(Exception):
    """NOAA did not give us a usable picture. .quick is true when it
    refused rather than timed out, so a smaller request is worth a try."""

    def __init__(self, msg, quick=False):
        super().__init__(msg)
        self.quick = quick


class ChartPending(Exception):
    """Being fetched from NOAA now, with nothing coarser to show
    meanwhile. Ask again shortly."""


# NOAA's two flat land colours. A square that is nothing but land stays
# land however far you zoom in, so its children need no fetching.
LAND = {(244, 232, 193), (239, 216, 163)}
NONE = (0, 0, 0)                # what NOAA sends where it drew nothing
RECHECK = 6 * 3600              # how soon to ask again about one of those


def xy(lat, lon, z):
    n = 2 ** z
    s = math.sin(math.radians(lat))
    return ((lon + 180) / 360 * n,
            (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n)


def latlon(x, y, z):
    n = 2 ** z
    return (math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n)))),
            x / n * 360 - 180)


def nm(a, b):
    p, q = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    h = (math.sin((q - p) / 2) ** 2
         + math.cos(p) * math.cos(q) * math.sin(dl / 2) ** 2)
    return 2 * 3440.065 * math.asin(math.sqrt(h))


def fetch(z, bx, by, k, timeout):
    """The k-by-k block whose top-left square is (bx, by), as PNG bytes."""
    span = 2 * SHIFT / 2 ** z
    x0, y1 = -SHIFT + bx * span, SHIFT - by * span
    url = EXPORT + ("?bbox=%.6f,%.6f,%.6f,%.6f&bboxSR=3857&imageSR=3857"
                    "&size=%d,%d&format=png32&transparent=false&f=image"
                    % (x0, y1 - k * span, x0 + k * span, y1,
                       256 * k, 256 * k))
    try:
        with urllib.request.urlopen(urllib.request.Request(
                url, headers={"User-Agent": UA}), timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise ChartError("HTTP %d" % e.code, quick=True)
    except Exception as e:                                # noqa: BLE001
        raise ChartError(str(e) or type(e).__name__)
    # ArcGIS reports some failures as a 200 with JSON in it.
    if not body.startswith(PNG):
        raise ChartError("not a picture", quick=True)
    return body


def cut(body, k):
    """{(dx, dy): (png, plain)} from a block. plain: one flat colour."""
    if k == 1 and Image is None:
        return {(0, 0): (body, False)}
    try:
        im = Image.open(io.BytesIO(body)).convert("RGB")
    except Exception as e:                                # noqa: BLE001
        raise ChartError("damaged picture: %s" % e, quick=True)
    if im.size != (256 * k, 256 * k):
        # A server that caps the size answers with a smaller picture.
        raise ChartError("asked for %d px, got %dx%d"
                         % (256 * k, im.size[0], im.size[1]), quick=True)
    out = {}
    for dy in range(k):
        for dx in range(k):
            t = im.crop((dx * 256, dy * 256, dx * 256 + 256, dy * 256 + 256))
            plain = all(a == b for a, b in t.getextrema())
            # A chart uses few colours: a palette is a third of the size.
            t = t.quantize(256, method=Image.Quantize.MEDIANCUT,
                           dither=Image.Dither.NONE)
            b = io.BytesIO()
            t.save(b, "PNG")
            out[(dx, dy)] = (b.getvalue(), plain)
    return out


class Charts:
    """The store, and the way to NOAA for what it does not hold."""

    def __init__(self, path=DB):
        self.path = path
        self._local = threading.local()
        self._guard = threading.Lock()
        self._jobs = {}                 # block -> Event set when it is done
        self._order = []                # blocks waiting, newest last
        self._more = threading.Semaphore(0)
        self._workers = 0
        self._colour = {}               # flat picture -> its colour
        self._failed = {}               # block -> when it last failed
        self._gate = threading.Semaphore(3)
        self._stale = []
        self._wake = threading.Event()
        self._thread = None
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        c = self.con()
        c.execute("PRAGMA journal_mode=WAL")
        # Open water and bare land repeat endlessly, so pictures are stored
        # once each and squares point at them.
        c.executescript(
            "CREATE TABLE IF NOT EXISTS pic(h TEXT PRIMARY KEY, png BLOB);"
            "CREATE TABLE IF NOT EXISTS tile(z INT, x INT, y INT, h TEXT,"
            " plain INT, at REAL, PRIMARY KEY(z, x, y)) WITHOUT ROWID;"
            "CREATE INDEX IF NOT EXISTS tile_at ON tile(at);")

    def con(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    def close(self):
        """Close this thread's connection. The web server makes a thread
        per request, so leaving it to the collector would pile them up."""
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None

    def look(self, z, x, y):
        return self.con().execute(
            "SELECT p.png, t.h, t.at FROM tile t JOIN pic p ON p.h = t.h"
            " WHERE t.z=? AND t.x=? AND t.y=?", (z, x, y)).fetchone()

    def keep(self, z, bx, by, tiles):
        if shutil.disk_usage(os.path.dirname(self.path) or ".").free < MIN_FREE:
            return False
        now, c = time.time(), self.con()
        c.execute("BEGIN IMMEDIATE")
        try:
            for (dx, dy), (png, plain) in tiles.items():
                h = hashlib.sha1(png).hexdigest()
                c.execute("INSERT OR IGNORE INTO pic VALUES(?,?)", (h, png))
                c.execute("INSERT OR REPLACE INTO tile VALUES(?,?,?,?,?,?)",
                          (z, bx + dx, by + dy, h, int(plain), now))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        return True

    def block(self, z, x, y, k, timeout):
        """Fetch and keep the k-block holding (x, y)."""
        bx, by = x // k * k, y // k * k
        with self._gate:
            tiles = cut(fetch(z, bx, by, k, timeout), k)
        return bx, by, tiles, self.keep(z, bx, by, tiles)

    def get(self, z, x, y):
        """(png, tag, low) for one square, always at once.

        low is true when the picture is a coarser chart enlarged to stand
        in for one being fetched: show it, and ask again. Raises
        ChartPending or ChartError when there is not even that."""
        n = 2 ** z
        if not (MINZ <= z <= MAXZ and 0 <= x < n and 0 <= y < n):
            raise ChartError("no such square")
        k = 4 if Image else 1
        key = (z, x // k, y // k)
        failed = time.time() - self._failed.get(key, 0) < 30
        row = self.look(z, x, y)
        if row and self._flat(row[1], row[0]) != NONE:
            if time.time() - row[2] > STALE_DAYS * 86400:
                self._later(z, x // 8 * 8, y // 8 * 8)
            return row[0], row[1], False
        if row:
            # Solid black is NOAA drawing nothing: no chart there, or a
            # picture that went wrong. If a coarser chart has something,
            # show that, and check again now and then.
            again = time.time() - row[2] > RECHECK and not failed
            up = self._above(z, x, y)
            if again:
                self._ask(key, k)
            if up:
                return up[0], up[1], again
            return row[0], row[1], False
        up = self._above(z, x, y)
        if up and up[2] in LAND:
            self._later(z, x // 8 * 8, y // 8 * 8)
            return up[0], up[1], False
        if failed:
            if up:
                return up[0], up[1], True
            raise ChartError("NOAA did not answer a moment ago")
        # Never make the browser sit through the fetch. It has six
        # connections to this server for everything, and squares that
        # held them for 20 s each stalled the live positions too.
        self._ask(key, k)
        if up:
            return up[0], up[1], True
        raise ChartPending()

    def held(self, z, x, y, exact=True):
        """(png, tag) from disk only, enlarged from a coarser square if
        need be; None if there is nothing. Never asks NOAA."""
        row = self.look(z, x, y) if exact else None
        if row and self._flat(row[1], row[0]) != NONE:
            return row[0], row[1]
        up = self._above(z, x, y)
        return (up[0], up[1]) if up else None

    def _flat(self, h, png):
        """The colour of a one-colour picture, else None."""
        if Image is None or len(png) > 200:
            return None
        if h not in self._colour:
            im = Image.open(io.BytesIO(png)).convert("RGB")
            ex = im.getextrema()
            self._colour[h] = (tuple(a for a, _ in ex)
                               if all(a == b for a, b in ex) else None)
        return self._colour[h]

    def _above(self, z, x, y):
        """(png, tag, flat colour) cut from the nearest coarser square
        that has something on it and enlarged to stand in for this one."""
        if Image is None:
            return None
        for d in range(1, z - MINZ + 1):
            r = self.look(z - d, x >> d, y >> d)
            if r is None:
                continue
            col = self._flat(r[1], r[0])
            if col == NONE:
                continue
            if col:
                return r[0], r[1], col
            f = 2 ** d
            w = 256 / f
            left, top = (x % f) * w, (y % f) * w
            im = Image.open(io.BytesIO(r[0])).convert("RGB").resize(
                (256, 256), Image.Resampling.BICUBIC,
                box=(left, top, left + w, top + w))
            b = io.BytesIO()
            im.save(b, "PNG", compress_level=1)
            return b.getvalue(), "%s-%d-%d-%d" % (r[1], d, x % f, y % f), None
        return None

    def _ask(self, key, k):
        """Queue a block, or move it to the front if already queued: what
        is on screen now matters more than what was panned past."""
        with self._guard:
            ev = self._jobs.get(key)
            if ev is None:
                ev = self._jobs[key] = threading.Event()
                self._order.append(key)
                if len(self._order) > 60:
                    self._jobs.pop(self._order.pop(0)).set()
                if self._workers < 3:
                    self._workers += 1
                    threading.Thread(target=self._work, args=(k,),
                                     daemon=True).start()
                self._more.release()
            elif key in self._order:
                self._order.remove(key)
                self._order.append(key)
            return ev

    def _work(self, k):
        while True:
            self._more.acquire()
            with self._guard:
                if not self._order:
                    continue                    # it was dropped as too old
                key = self._order.pop()
            z, x, y = key[0], key[1] * k, key[2] * k
            try:
                try:
                    ok = self.block(z, x, y, k, 60)[3]
                except ChartError as e:
                    if k == 1 or not e.quick:
                        raise
                    ok = all([self.block(z, x + i, y + j, 1, 30)[3]
                              for i in range(k) for j in range(k)])
                if ok:
                    self._failed.pop(key, None)
                else:
                    self._failed[key] = time.time()     # disk is full
            except Exception:                             # noqa: BLE001
                if len(self._failed) > 5000:
                    self._failed.clear()
                self._failed[key] = time.time()
            with self._guard:
                self._jobs.pop(key).set()

    # ---- keeping them current -----------------------------------------
    def _later(self, z, bx, by):
        with self._guard:
            if (z, bx, by) not in self._stale and len(self._stale) < 500:
                self._stale.append((z, bx, by))
        self._wake.set()

    def start_refresh(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._refresh, daemon=True)
            self._thread.start()

    def _refresh(self):
        """One block a minute at most: what somebody just looked at first,
        otherwise whatever is oldest."""
        while True:
            pause = 60
            try:
                with self._guard:
                    job = self._stale.pop(0) if self._stale else None
                if job is None:
                    r = self.con().execute(
                        "SELECT z, x, y, at FROM tile ORDER BY at LIMIT 1"
                    ).fetchone()
                    if r and time.time() - r[3] > STALE_DAYS * 86400:
                        job = r[:3]
                    else:
                        pause = 3600
                if job:
                    self.block(job[0], job[1], job[2], 8 if Image else 1, 120)
            except Exception:                             # noqa: BLE001
                pause = 900          # offline, or NOAA is having a bad day
            self._wake.clear()
            self._wake.wait(pause)
            if pause == 60:
                time.sleep(5)

    def stats(self):
        c = self.con()
        rows = c.execute("SELECT z, COUNT(*), MIN(at) FROM tile"
                         " GROUP BY z ORDER BY z").fetchall()
        size = sum(os.path.getsize(self.path + s) for s in ("", "-wal")
                   if os.path.exists(self.path + s))
        return rows, size


# ---- filling the local area ---------------------------------------------

def seed_blocks(store, centre, miles, z, k):
    """Blocks at zoom z within reach that still need fetching.

    A block is skipped when every square above it (one zoom out) is a
    single flat colour: bare land or empty ocean. It is still fetched if
    anyone ever looks there."""
    reach = miles * SEED[z]
    dla = reach / 60.0
    dlo = dla / max(0.1, math.cos(math.radians(centre[0])))
    x0, y0 = xy(centre[0] + dla, centre[1] - dlo, z)
    x1, y1 = xy(centre[0] - dla, centre[1] + dlo, z)
    c, out = store.con(), []
    cut_at = time.time() - STALE_DAYS * 86400
    for bx in range(int(x0) // k * k, int(x1) + 1, k):
        for by in range(int(y0) // k * k, int(y1) + 1, k):
            # Nearest point of the block to the boat.
            top = latlon(bx, by, z)
            bot = latlon(bx + k, by + k, z)
            near = (min(max(centre[0], bot[0]), top[0]),
                    min(max(centre[1], top[1]), bot[1]))
            if nm(centre, near) > reach:
                continue
            have = c.execute(
                "SELECT COUNT(*) FROM tile WHERE z=? AND x>=? AND x<? AND"
                " y>=? AND y<? AND at>?",
                (z, bx, bx + k, by, by + k, cut_at)).fetchone()[0]
            if have == k * k:
                continue
            if z > 12:
                n, pl = c.execute(
                    "SELECT COUNT(*), SUM(plain) FROM tile WHERE z=? AND"
                    " x>=? AND x<? AND y>=? AND y<?",
                    (z - 1, bx // 2, (bx + k) // 2,
                     by // 2, (by + k) // 2)).fetchone()
                if n and n == pl:
                    continue
                if not n and z > 13:
                    continue          # the level above was itself skipped
            out.append((nm(centre, near), bx, by))
    out.sort()                                    # nearest first
    return [(bx, by) for _, bx, by in out]


def drop_blanks(store):
    """Forget black squares that a coarser chart says should have
    something on them, so that they are fetched once more."""
    c, n = store.con(), 0
    black = [h for h, p in c.execute(
        "SELECT h, png FROM pic WHERE LENGTH(png) < 200").fetchall()
        if store._flat(h, p) == NONE]
    if not black:
        return 0
    q = ",".join("?" * len(black))
    for z, x, y in c.execute(
            "SELECT t.z, t.x, t.y FROM tile t JOIN tile u ON u.z = t.z - 1"
            " AND u.x = t.x / 2 AND u.y = t.y / 2 WHERE t.h IN (%s)"
            " AND u.h NOT IN (%s)" % (q, q), black + black).fetchall():
        n += c.execute("DELETE FROM tile WHERE z=? AND x=? AND y=?",
                       (z, x, y)).rowcount
    return n


def seed_one(store, z, bx, by, k):
    """Fetch a block, in quarters if NOAA will not give it whole."""
    for wait in (0, 10):
        time.sleep(wait)
        try:
            if not store.block(z, bx, by, k, 180)[3]:
                raise SystemExit("stopping: less than %.0f GB free"
                                 % (MIN_FREE / 1e9))
            return 0
        except ChartError as e:
            err = e
            if e.quick:
                break
    if k <= 2:
        say("  z%d %d/%d gave up: %s" % (z, bx, by, err))
        return 1
    h = k // 2
    return sum(seed_one(store, z, bx + i * h, by + j * h, h)
               for i in (0, 1) for j in (0, 1))


def say(msg):
    print(time.strftime("%m-%d %H:%M:%S ") + msg, flush=True)


def seed(store, miles, centre=None):
    if Image is None:
        raise SystemExit("seeding needs Pillow (python3-pil)")
    if centre is None:
        a = sqlite3.connect("file:%s?mode=ro" % AIS_DB, uri=True)
        centre = a.execute("SELECT lat, lon FROM ais_self"
                           " WHERE id=1").fetchone()
        a.close()
        if not centre or centre[0] is None:
            raise SystemExit("no position yet in ais_self; use --lat --lon")
    k, missed, t0 = 8, 0, time.time()
    say("%d black squares to look at again" % drop_blanks(store))
    for z in sorted(SEED):
        todo = seed_blocks(store, centre, miles, z, k)
        say("zoom %d: %d pictures to fetch, out to %.0f miles"
            % (z, len(todo), miles * SEED[z]))
        t, bad_run = time.time(), 0
        for i, (bx, by) in enumerate(todo, 1):
            bad = seed_one(store, z, bx, by, k)
            missed += bad
            bad_run = bad_run + 1 if bad else 0
            if bad_run >= 5:
                raise SystemExit("stopping: NOAA is not answering. Run it "
                                 "again later; it carries on from here.")
            if i == 1 or i % 20 == 0 or i == len(todo):
                per = (time.time() - t) / i
                say("  %d of %d, %.1f s each, about %.0f min left at this"
                    " zoom" % (i, len(todo), per, per * (len(todo) - i) / 60))
            time.sleep(0.5)
    say("SEED DONE in %.1f h, %d gaps" % ((time.time() - t0) / 3600, missed))
    # Dropping them again counts the ones NOAA still draws black; they are
    # put straight back, since that is then the truth about them.
    c = store.con()
    c.execute("BEGIN")
    n = drop_blanks(store)
    c.execute("ROLLBACK")
    say("%d black squares where a coarser chart has something" % n)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=("seed", "status"))
    ap.add_argument("--miles", type=float, default=150, help="nautical")
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()
    store = Charts(a.db)
    if a.what == "seed":
        seed(store, a.miles,
             (a.lat, a.lon) if a.lat is not None and a.lon is not None
             else None)
    rows, size = store.stats()
    for z, n, old in rows:
        print("zoom %-2d %7d squares, oldest %s"
              % (z, n, time.strftime("%Y-%m-%d", time.localtime(old))))
    print("%.0f MB in %s" % (size / 1e6, a.db))


if __name__ == "__main__":
    sys.exit(main())
