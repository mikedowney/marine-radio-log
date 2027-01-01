#!/usr/bin/env python3
"""Pairing weather broadcasts with the official text. No network, no database
but temporary ones.

    python3 test_nws.py
"""
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import nws_text as N


def mww(hhmm, wmo, until, seas):
    return ("\001\n123 \nWHUS76 KLOX %s\nMWWLOX\n\nURGENT - MARINE WEATHER MESSAGE\n"
            "National Weather Service Los Angeles/Oxnard CA\n%s PST Fri Jan 1 2027\n\n"
            "PZZ655-012300-\n/O.CON.KLOX.GL.W.0040.270101T1100Z-270103T0500Z/\n"
            "Inner waters from Point Mugu to San Mateo Pt. CA including Santa\nCatalina and Anacapa Islands-\n"
            "%s PST Fri Jan 1 2027\n\n...SMALL CRAFT ADVISORY REMAINS IN EFFECT UNTIL 3 AM PST FRIDAY...\n"
            "...GALE WARNING REMAINS IN EFFECT FROM 3 AM FRIDAY TO %s\nPST SATURDAY...\n\n"
            "* WHAT...West winds 25 to 35 kt and combined seas %s ft.\n\n"
            "* IMPACTS...Strong winds will create dangerous sea conditions \n  which could capsize or damage"
            " small and large vessels.\n\nPRECAUTIONARY/PREPAREDNESS ACTIONS...\n\n"
            "Mariners should alter plans to avoid these hazardous conditions.\n\n&&\n\n$$\n\nRAT\n\003"
            % (wmo, hhmm, hhmm, until, seas))


BLOB = mww("209 AM", "011009", "9 PM", "9 to 14") + mww("827 AM", "011627", "11 PM", "8 to 12")
P = N.parse_products(BLOB)
OLD, NEW = "MWWLOX-202701011009", "MWWLOX-202701011627"
AT = datetime(2027, 1, 1, 13, 0, tzinfo=timezone.utc)
HEAD = ("Coast Guard Sector Los Angeles. Small craft advisory and gale warning, last updated %s "
        "Friday, January 1st, 2027. ")
BODY = ("Inner waters from Point Magoo to San Mateo Point, California, including Santa Catalina and Anacapa "
        "Islands. Small craft advisory remains in effect until 3 a.m. PST Friday. Gale warning remains in effect "
        "from 3 a.m. Friday to 9 p.m. PST Saturday. ")
TAIL = ("Strong winds will create dangerous sea conditions which could capsize or damage small and large vessels. "
        "Mariners should alter plans to avoid these hazardous conditions.")


def ids(*texts, at=AT, products=P):
    return [(f["id"], f["keys"], f["newer"]) for f in
            N.match([(i, at, t) for i, t in enumerate(texts)], products)[0]]


def test_parse():
    assert set(P) == {OLD, NEW}
    assert P[OLD]["issued"] == datetime(2027, 1, 1, 10, 9, tzinfo=timezone.utc)


def test_times_as_they_are_heard():
    for t in ("209 a.m.", "2:09 a.m.", "2.09 A.M.", "2-0-9 a.m.", "two oh nine a.m."):
        assert ids(HEAD % t + BODY + TAIL) == [(OLD, [0], None)], t


def test_split_by_a_pause():
    assert ids(HEAD % "2:09 a.m." + BODY, TAIL * 2) == [(OLD, [0, 1], None)]


def test_refusals():
    say = HEAD % "2:09 a.m." + BODY + TAIL
    assert not ids(HEAD % "2:19 a.m." + BODY + TAIL)                    # no such text
    assert not ids(HEAD % "2:09 p.m." + BODY + TAIL)                    # wrong half of the day
    assert not ids(say.replace("January 1st", "December 31st"))         # wrong day
    assert not ids(say.replace(" a.m. Friday, January 1st, 2027", ""))  # a bare number
    assert not ids(say.replace("9 p.m.", "6 p.m.").replace("3 a.m.", "1 a.m."))     # wrong hours
    assert not ids(say, at=datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc))        # not out yet
    assert not ids(say, products={NEW: P[NEW]})                         # the right one is missing
    assert not ids("Buoy 2:09 a.m. January 1st is extinguished. Transit the area with caution and report "
                   "any updates to the Coast Guard on channel 16 or by telephone. The safety zone is closed "
                   "to all vessels until further notice.")


def test_out_of_date():
    say = HEAD % "2:09 a.m." + BODY + TAIL
    assert ids(say, at=datetime(2027, 1, 1, 16, 35, tzinfo=timezone.utc))[0][2] is None     # 8 minutes
    assert ids(say, at=datetime(2027, 1, 1, 17, 0, tzinfo=timezone.utc))[0][2] == NEW


ZONES = {650: "EAST SANTA BARBARA CHANNEL FROM PT. CONCEPTION TO PT. MUGU CA \nINCLUDING SANTA CRUZ ISLAND\n",
         655: "INNER WATERS FROM POINT MUGU TO SAN MATEO PT. CA INCLUDING SANTA \nCATALINA AND ANACAPA ISLANDS\n",
         673: "WATERS FROM PT. SAL TO SANTA CRUZ ISLAND CA AND WESTWARD 60 NM \nINCLUDING SAN MIGUEL AND SANTA ROSA"
              " ISLANDS\n",
         676: "OUTER WATERS FROM SANTA CRUZ ISLAND TO SAN CLEMENTE ISLAND TO 60 NM \nOFFSHORE INCLUDING SAN NICOLAS"
              " AND SANTA BARBARA ISLANDS\n"}


def wcn(hhmm, wmo, *segs):
    t = ("\001\n9 \nWWUS66 KLOX %s\nWCNLOX\n\nWATCH COUNTY NOTIFICATION FOR WATCH 1\n"
         "NATIONAL WEATHER SERVICE LOS ANGELES/OXNARD CA\n%s PST FRI JAN 1 2027\n\n" % (wmo, hhmm))
    for act, say, zones in segs:
        t += ("PZZ%s-012000-\n/O.%s.KLOX.TO.A.0001.000000T0000Z-270101T2000Z/\n\n%s\n\nIN CALIFORNIA THE ADJACENT"
              " COASTAL WATERS INCLUDED ARE\n\n%s\n$$\n\n" % ("-".join(map(str, zones)), act, say,
                                                          "\n".join(ZONES[z] for z in zones)))
    return t + "\003"


def watches():
    on = "TORNADO WATCH 1 REMAINS VALID UNTIL NOON PST TODAY FOR THE\nFOLLOWING AREAS"
    off = "THE NATIONAL WEATHER SERVICE HAS CANCELLED TORNADO WATCH 1 FOR\nTHE FOLLOWING AREAS"
    return N.parse_products(wcn("850 AM", "011650", ("CON", on, (650, 655, 673, 676)))
                            + wcn("900 AM", "011700", ("CAN", off, (650, 673, 676)), ("CON", on, (655,))))


WATCH = ("National Weather Service Tornado Watch. Tornado Watch 1 is in effect until 12 p.m. Pacific Standard Time "
         "for the following location. Adjacent coastal waters included are ")
INNER = "Inner waters from Point McGuire to San Mateo Point, California, including Santa Catalina and Anacapa Island. "
REST = ("East Santa Barbara Channel from Point Conception to Point McGuire, California, including Santa Cruz Island. "
        "Waters from Point Sal to San Cousin, California, westward, 60 nautical miles, including San Miguel and Santa "
        "Rosa Island. Outer waters from Santa Cruz Island to Santa Medal to 60 nautical miles, including San Nicolas "
        "and Santa Barbara Islands. ")


def test_watch():
    w = watches()
    at = datetime(2027, 1, 1, 17, 48, tzinfo=timezone.utc)
    full, less = "WCNLOX-202701011650", "WCNLOX-202701011700"
    # All four areas are the version before three of them were cancelled.
    assert ids(WATCH + REST + INNER, at=at, products=w) == [(full, [0], less)]
    assert ids(WATCH + INNER, at=at, products=w) == [(less, [0], None)]
    # After something else in the same broadcast, each keeps to its own.
    both = dict(P, **w)
    assert ids(HEAD % "2:09 a.m." + BODY + TAIL, WATCH + REST + INNER, at=at, products=both) == [
        (OLD, [0], NEW), (full, [1], less)]
    assert not ids((WATCH + INNER).replace("Watch 1", "Watch 2"), at=at, products=w)
    assert not ids((WATCH + INNER).replace("12 p.m.", "3 p.m."), at=at, products=w)
    assert not ids((WATCH + INNER).replace("Tornado", "Severe Thunderstorm"), at=at, products=w)
    f = N.match([(0, at + timedelta(hours=3), WATCH + INNER)], w)[0][0]
    assert f["ended"] == "2027-01-01T20:00:00+00:00"


def test_expired():
    say = HEAD % "2:09 a.m." + BODY + TAIL
    f = lambda at: N.match([(0, at, say)], P)[0][0]["ended"]
    assert f(datetime(2027, 1, 3, 4, 59, tzinfo=timezone.utc)) is None
    assert f(datetime(2027, 1, 3, 5, 1, tzinfo=timezone.utc)) == "2027-01-03T05:00:00+00:00"


def test_readable():
    t = N.readable(P[OLD]["text"])
    assert "PZZ" not in t and "/O." not in t and "RAT" not in t and "$$" not in t
    assert "\n\n...GALE WARNING REMAINS IN EFFECT FROM 3 AM FRIDAY TO 9 PM PST SATURDAY...\n\n" in t


def test_service():
    now = datetime.now(timezone.utc)
    at = now - timedelta(hours=2)
    moved = {}
    for k, p in P.items():
        moved[k] = dict(p, issued=at - timedelta(hours=3 if k == OLD else -5))
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "watchkeeper.db")
        c = sqlite3.connect(os.path.join(d, "nws.db"))      # as the first version made it
        c.executescript(N.SCHEMA.replace(" ended TEXT,", ""))
        c.close()
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE messages (started_at, channel, duration_s, transcript)")
        c.executemany("INSERT INTO messages VALUES (?,?,?,?)", [
            (at.isoformat(), "Ch22A USCG", 30, HEAD % "2:09 a.m." + BODY),
            ((at + timedelta(seconds=32)).isoformat(), "Ch22A USCG", 30, None),
            (at.isoformat(), "Ch16 Distress", 30, HEAD % "2:09 a.m." + BODY)])
        c.commit()
        s = N.Service(db, ["LOX", "bad office"])
        assert s.offices == ["LOX"]
        keep = N.fetch
        try:
            def down(*a, **k):
                raise OSError("no internet")
            N.fetch = down
            assert s.download() == 0 and s.error and not s.pair()[0][2] and not s.tags()
            N.fetch = lambda *a, **k: moved
            s.download()
        finally:
            N.fetch = keep
        s._cache = (None, {})
        s.pair()
        assert list(s.tags()) == [(at.isoformat(), "Ch22A USCG")]
        assert s.pair() == []                   # nothing has changed
        # The second half is transcribed later, and then belongs to it too.
        c.execute("UPDATE messages SET transcript=? WHERE transcript IS NULL", (TAIL * 2,))
        c.commit()
        c.close()
        s.pair()
        s._cache = (None, {})
        assert len(s.tags()) == 2
        again = N.Service(db, ["LOX"])          # a restart
        assert set(again.products) == {OLD, NEW} - ({NEW} if NEW not in s.products else set())
        t = again.texts([OLD, "../etc/passwd"])
        assert len(t) == 1 and t[0]["url"].endswith("-KLOX-WHUS76-MWWLOX")


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok  " + k)
    print("\nall NWS tests passed")
