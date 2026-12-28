#!/usr/bin/env python3
"""Apply words.txt, and the built-in word fixes, to the last 2 days of the log.

    reword.py            show what would change, then ask before saving
    reword.py --yes      save without asking
    reword.py --undo     put back the last run (repeat for the one before)
    reword.py --days 5   further back than 2 days
    reword.py --tags     look for missing vessel tags on every message, not
                         only the reworded ones (slower)

Each message is worked out again from its wording before this tool first
touched it, so changing or removing a line in words.txt also puts right what
that line did here earlier. Messages corrected by hand are left alone. When a
reworded message now names a vessel, she is tagged, at her position when it
was said. Tags are only ever added.
"""
import argparse, collections, difflib, json, os, re, sqlite3, sys, time
from datetime import datetime, timedelta, timezone

H = os.path.expanduser("~")
W = os.path.join(H, "watchkeeper")
STATE = os.path.join(W, "reword_state.json")
FIRST = os.path.join(W, "fixlog_undo.json")     # left by the one-off version
KEEP_RUNS = 10
sys.path.insert(0, H)
sys.dont_write_bytecode = True
# asr_engines needs the receiver's own Python; switch to it when run directly.
_VENV = os.path.join(H, "venv_wx", "bin", "python")
if os.path.exists(_VENV) and os.path.abspath(sys.prefix) != os.path.join(H, "venv_wx"):
    os.execv(_VENV, [_VENV, os.path.abspath(__file__)] + sys.argv[1:])


def con(name, rw=False):
    c = sqlite3.connect("file:%s?mode=%s" % (os.path.join(W, name), "rw" if rw else "ro"),
                        uri=True, timeout=60)
    c.row_factory = sqlite3.Row
    return c


def load_state():
    """base: "time|channel" -> [first text, first note, text now]. runs: for --undo."""
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        pass
    st = {"base": {}, "runs": []}
    if os.path.exists(FIRST):
        u = json.load(open(FIRST))
        run = {"when": "first run", "text": [], "tags": u["tags"]}
        for tab, s, ch, old, why, new in u["text"]:
            if tab == "history":
                st["base"]["%s|%s" % (s, ch)] = [old, why, new]
                run["text"].append([s, ch, old, why, new, None])
        st["runs"].append(run)
    return st


def save_state(st):
    cut = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    st["base"] = {k: v for k, v in st["base"].items() if k > cut}
    st["runs"] = st["runs"][-KEEP_RUNS:]
    with open(STATE + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(STATE + ".tmp", STATE)


def put(w, s, ch, old, new, why):
    """One message, in both tables, only where it still says `old`."""
    n = 0
    for tab in ("history", "messages"):
        q = w.execute("UPDATE %s SET transcript=?, reject_reason=? WHERE started_at=?"
                      " AND channel=? AND transcript=?" % tab, (new, why, s, ch, old))
        n += q.rowcount if tab == "history" else 0
    return n


def undo():
    st = load_state()
    if not st["runs"]:
        sys.exit("Nothing to undo.")
    run = st["runs"].pop()
    w, a, n, k = con("watchkeeper.db", True), con("ais.db", True), 0, 0
    with w:
        for s, ch, old, why, new, base in run["text"]:
            n += put(w, s, ch, new, old, why)
            key = "%s|%s" % (s, ch)
            if base:
                st["base"][key] = base
            else:
                st["base"].pop(key, None)
    with a:
        for s, ch, m, at in run["tags"]:
            k += a.execute("DELETE FROM message_vessel WHERE started_at=? AND channel=?"
                           " AND mmsi=? AND tagged_at=?", (s, ch, m, at)).rowcount
    save_state(st)
    if os.path.exists(FIRST):
        os.rename(FIRST, FIRST + ".done")
    print("Undone (%s): %d messages put back, %d tags removed. words.txt is as you left it."
          % (run["when"], n, k))


def shown(old, new):
    """Just the part that changed, with a word or two either side."""
    a, b, out = old.split(), new.split(), []
    for t, i, j, k, l in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if t != "equal":
            out.append("%s [%s -> %s] %s" % (" ".join(a[max(0, i-2):i]), " ".join(a[i:j]),
                                             " ".join(b[k:l]), " ".join(a[j:j+2])))
    return " | ".join(x.strip() for x in out)


def find_tags(M, rows, days):
    """Vessels named in rows [(started_at, channel, text, own_lat, own_lon)] and not yet tagged."""
    wk, ais, trk = con("watchkeeper.db"), con("ais.db"), con("audio/ais_track.db")
    freq = collections.Counter()
    for (t,) in wk.execute("SELECT transcript FROM history WHERE transcript IS NOT NULL"):
        freq.update(x.lower() for x in M.PLAINWORD.findall(t))
    M.WORD_FREQ.update(freq)
    names = {int(r[0]): r[1] for r in ais.execute("SELECT mmsi, name FROM ais_vessel WHERE name IS NOT NULL")}
    try:
        favs = [r[0] for r in ais.execute("SELECT mmsi FROM ais_favourite")]
    except sqlite3.Error:
        favs = []
    try:
        me = ais.execute("SELECT lat, lon FROM ais_self WHERE id=1").fetchone()
    except sqlite3.Error:
        me = None
    seen = collections.defaultdict(set)
    for m, h in trk.execute("SELECT DISTINCT mmsi, t/1800 FROM ais_track WHERE t >= ?",
                            (int(time.time() - days*86400) - 7200,)):
        if m in names:
            seen[h].add(m)
    out, cache, now = [], {}, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    for i, (s, ch, said, ol, oo) in enumerate(rows, 1):
        at = int(datetime.fromisoformat(s).timestamp())
        h = at // 1800
        if h not in cache:
            cache.clear()
            cache[h] = M.compile_vessels([(m, names[m], 0., 0., 60, None)
                                          for m in seen.get(h, set()) | seen.get(h-1, set()) | seen.get(h-2, set())], favs)
        hits = M.match_all(said, cache[h])
        had = {int(r[0]) for r in ais.execute("SELECT mmsi FROM message_vessel WHERE started_at=? AND channel=?", (s, ch))} if hits else set()
        seq = len(had)
        for x in hits:
            # One-word names are too often something else for a bulk change.
            if int(x["mmsi"]) in had or (len(x["words"]) < 2 and not x.get("fav") and not re.search(
                    r"\bvessel\s+%s\b" % re.escape(x["core"]), said, re.I)):
                continue
            f = trk.execute("SELECT t, lat, lon, sog FROM ais_track WHERE mmsi=? AND t<=? AND t>=?"
                            " ORDER BY t DESC LIMIT 1", (x["mmsi"], at + 120, at - 3600)).fetchone()
            if not f:
                continue
            la, lo, d, b = f["lat"]/1e6, f["lon"]/1e6, None, None
            if ol is None and me:
                ol, oo = me[0], me[1]
            if ol is not None:
                d, b = M.haversine_nm(ol, oo, la, lo), M.bearing_deg(ol, oo, la, lo)
            out.append((s, ch, int(x["mmsi"]), x["name"], x["role"], seq, la, lo, ol, oo, d, b, x["rule"],
                        max(0, at - f["t"]), None if f["sog"] is None else f["sog"]/10., now))
            seq += 1
        if i % 200 == 0:
            print("\rlooking for vessels: %d of %d " % (i, len(rows)), end="", flush=True)
    if len(rows) >= 200:
        print()
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--undo", action="store_true")
    ap.add_argument("--tags", action="store_true")
    ap.add_argument("--days", type=float, default=2)
    o = ap.parse_args()
    if o.undo:
        return undo()
    import ais_match as M
    import asr_engines as ae
    ae.WORDS.refresh()
    print("words.txt: %d corrections" % len(ae.WORDS.pairs))
    for no, line, why in ae.WORDS.problems:
        print("  line %d SKIPPED, %s: %s" % (no, why, line))

    st, wk = load_state(), con("watchkeeper.db")
    cut = (datetime.now(timezone.utc) - timedelta(days=o.days)).isoformat()
    hand = set()
    if wk.execute("SELECT 1 FROM sqlite_master WHERE name='corrections'").fetchone():
        hand = {(r[0], r[1]) for r in wk.execute("SELECT started_at, channel FROM corrections WHERE started_at >= ?", (cut,))}
    rows = wk.execute("SELECT started_at s, channel ch, transcript t, reject_reason why, own_lat, own_lon FROM history"
                      " WHERE started_at >= ? AND trim(coalesce(transcript,'')) <> '' ORDER BY started_at DESC", (cut,)).fetchall()
    text, look = [], []
    for r in rows:
        if (r["s"], r["ch"]) in hand:
            continue
        old = st["base"].get("%s|%s" % (r["s"], r["ch"]))
        if old and old[2] != r["t"]:
            old = None                          # changed since by something else
        src, note = (old[0], old[1]) if old else (r["t"], r["why"])
        new, fx = ae.correct_vocabulary(src)
        if new != r["t"]:
            why = note
            if fx and new != src:
                add = "vocabulary corrected: " + ", ".join('"%s" -> "%s"' % f for f in fx[:3])
                why = (note + "; " + add) if note else add
            text.append((r["s"], r["ch"], r["t"], r["why"], new, old, why, src, note))
        if new != r["t"] or o.tags:
            look.append((r["s"], r["ch"], new, r["own_lat"], r["own_lon"]))
    tags = find_tags(M, look, o.days) if look else []

    local = lambda s: datetime.fromisoformat(s).astimezone().strftime("%m-%d %H:%M")
    print("%d messages in the last %g days: %d to reword, %d vessel tags to add\n" % (len(rows), o.days, len(text), len(tags)))
    for t in text[:60]:
        print("  %s %-5s %s" % (local(t[0]), t[1][:5], shown(t[2], t[4])[:170]))
    if len(text) > 60:
        print("  ... and %d more" % (len(text) - 60))
    said = {(x[0], x[1]): x[2] for x in look}
    for t in tags[:60]:
        print("  %s %-5s + tag %-20s %s" % (local(t[0]), t[1][:5], t[3], said.get((t[0], t[1]), "")[:90]))
    if len(tags) > 60:
        print("  ... and %d more tags" % (len(tags) - 60))
    if not text and not tags:
        print("Nothing to change.")
        return
    if not o.yes:
        try:
            if input("\nSave these? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Nothing saved.")
                return
        except (EOFError, KeyboardInterrupt):
            print("\nNothing saved.")
            return

    # The undo record first: if anything below fails, it can still be put back.
    run = {"when": datetime.now().strftime("%Y-%m-%d %H:%M"),
           "text": [[s, ch, was, why0, new, base] for s, ch, was, why0, new, base, _, _, _ in text],
           "tags": [[t[0], t[1], t[2], t[15]] for t in tags]}
    st["runs"].append(run)
    for s, ch, was, why0, new, base, why, src, note in text:
        st["base"]["%s|%s" % (s, ch)] = [src, note, new]
    save_state(st)
    w, n, k = con("watchkeeper.db", True), 0, 0
    for i in range(0, len(text), 50):           # short writes: the receiver shares this file
        with w:
            for s, ch, was, why0, new, base, why, src, note in text[i:i+50]:
                n += put(w, s, ch, was, new, why)
    a = con("ais.db", True)
    with a:
        for t in tags:
            k += a.execute("INSERT OR IGNORE INTO message_vessel(started_at, channel, mmsi, name, role, seq, lat, lon,"
                           " own_lat, own_lon, distance_nm, bearing_deg, rule, pos_age_s, sog, tagged_at)"
                           " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", t).rowcount
    print("Saved: %d reworded, %d tags added. To put it back: reword.py --undo" % (n, k))


if __name__ == "__main__":
    main()
