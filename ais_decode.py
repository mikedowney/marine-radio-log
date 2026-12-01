"""Minimal AIS decoder: only what the vessel-tagging feature needs.

Types 1/2/3 and 18/19 for position, 5 and 24 for name and ship type.
Everything else is ignored. Deliberately small and dependency-free: it
runs beside the watch, so it must never be the reason something falls
over.
"""

import collections, re

SIXBIT = ("@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_ !\"#$%&'()*+,-./"
          "0123456789:;<=>?")
TAG = re.compile(r"^\\([^\\]*)\\(.*)$")
POS_TYPES = (1, 2, 3, 18, 19)


def split_tag(line):
    """('c:123,t:INTERNET*2E', '!AXVDM,...') or (None, line)."""
    m = TAG.match(line)
    return (m.group(1), m.group(2)) if m else (None, line)


def tag_time(tag):
    if not tag:
        return None
    for part in tag.split(","):
        if part.startswith("c:"):
            try:
                return int(part[2:].split("*")[0])
            except ValueError:
                return None
    return None


def tag_source(tag):
    if not tag:
        return None
    for part in tag.split(","):
        if part.startswith("t:"):
            return part[2:].split("*")[0]
    return None


def sixbit(payload):
    bits = []
    for ch in payload:
        v = ord(ch) - 48
        if v > 40:
            v -= 8
        if v < 0 or v > 63:
            return None
        bits.append(format(v, "06b"))
    return "".join(bits)


def _u(b, i, n):
    return int(b[i:i + n], 2) if len(b) >= i + n else None


def _s(b, i, n):
    if len(b) < i + n:
        return None
    v = int(b[i:i + n], 2)
    return v - (1 << n) if b[i] == "1" else v


def _txt(b, i, n):
    if len(b) < i + n:
        return None
    out = ""
    for k in range(i, i + n - 5, 6):
        out += SIXBIT[int(b[k:k + 6], 2)]
    return out.split("@")[0].strip() or None


class Reassembler:
    """AIS sentences may be split across lines. Keeps partial groups by
    (sequence id, channel) and drops anything stale so a lost fragment
    cannot leak memory."""

    def __init__(self, limit=400):
        self.parts = collections.OrderedDict()
        self.limit = limit

    def feed(self, sentence):
        f = sentence.split(",")
        if len(f) < 7 or f[0][-3:] not in ("VDM", "VDO"):
            return None
        try:
            total, num = int(f[1]), int(f[2])
        except ValueError:
            return None
        talker = f[0][1:3]
        if total == 1:
            return talker, f[5]
        # A fragment number outside 1..total is not a fragment of this
        # group. Without this the group can never complete and simply
        # ages out, which is the right outcome for a corrupt sentence --
        # and it is what keeps the join below safe.
        if not 1 <= num <= total:
            return None
        key = (f[3], f[4])
        slot = self.parts.setdefault(key, {})
        slot[num] = f[5]
        self.parts.move_to_end(key)
        while len(self.parts) > self.limit:
            self.parts.popitem(last=False)
        # Counting the fragments is not the same as having them. A group
        # of 1 and 3 where 2 was expected satisfies len(slot) == total
        # and then raises KeyError on the missing one -- which, over the
        # air, is one corrupted character away at any time. The
        # exception escaped feed(), broke the receive loop, dropped the
        # connection to the feed and threw away up to COMMIT_EVERY
        # seconds of uncommitted positions, logging only "AIS feed: 2".
        if len(slot) == total and all(i + 1 in slot for i in range(total)):
            self.parts.pop(key, None)
            return talker, "".join(slot[i + 1] for i in range(total))
        return None


# A vessel's size, from the four dimension fields every static message
# carries: distance from the positioning antenna to bow, stern, port
# and starboard. Length is bow+stern, beam is port+starboard.
#
# Zero is the "not available" sentinel for all four, and a fitting with
# the antenna hard against one end legitimately reports 0 for that
# side, so the zero test is on the TOTAL rather than on each field.
#
# The ceilings are the other sentinel and have to be tested per field.
# 511 is the largest a 9-bit field holds and means "at least this far",
# not a measurement: the longest ship ever built was 458 m and nothing
# afloat now passes 400, so a 511 is a transponder declining to answer.
# Measured on this station: 31 of 1238 vessels reported exactly 511 m,
# every one of them bow=511 with stern=0. Reporting that as a length
# drew them at maximum size and told the operator "511 m", which is a
# claim about the vessel rather than a reading from her. Unknown is
# the honest answer, and the map already draws unknown properly.
DIM_MAX_FORE_AFT = 511          # 9 bits
DIM_MAX_ATHWART = 63            # 6 bits


def _dims(b, i):
    """-> (length_m, beam_m), either None if not credibly reported."""
    bow, stern = _u(b, i, 9), _u(b, i + 9, 9)
    port, star = _u(b, i + 18, 6), _u(b, i + 24, 6)
    length = None if (bow >= DIM_MAX_FORE_AFT
                      or stern >= DIM_MAX_FORE_AFT) else (bow + stern) or None
    beam = None if (port >= DIM_MAX_ATHWART
                    or star >= DIM_MAX_ATHWART) else (port + star) or None
    return (length, beam)


def decode(payload):
    """-> dict with mmsi and whatever of name/position was present."""
    b = sixbit(payload)
    if not b or len(b) < 38:
        return None
    t = _u(b, 0, 6)
    out = {"mtype": t, "mmsi": _u(b, 8, 30)}
    if t in (1, 2, 3) and len(b) >= 128:
        out["sog"] = _u(b, 50, 10) / 10.0
        out["lon"] = _s(b, 61, 28) / 600000.0
        out["lat"] = _s(b, 89, 27) / 600000.0
        out["cog"] = _u(b, 116, 12) / 10.0
    elif t == 18 and len(b) >= 124:
        out["sog"] = _u(b, 46, 10) / 10.0
        out["lon"] = _s(b, 57, 28) / 600000.0
        out["lat"] = _s(b, 85, 27) / 600000.0
        out["cog"] = _u(b, 112, 12) / 10.0
    elif t == 19 and len(b) >= 263:
        out["sog"] = _u(b, 46, 10) / 10.0
        out["lon"] = _s(b, 57, 28) / 600000.0
        out["lat"] = _s(b, 85, 27) / 600000.0
        out["cog"] = _u(b, 112, 12) / 10.0
        out["name"] = _txt(b, 143, 120)
        if len(b) >= 301:
            out["length"], out["beam"] = _dims(b, 271)
    elif t == 5 and len(b) >= 240:
        out["name"] = _txt(b, 112, 120)
        out["ship_type"] = _u(b, 232, 8)
        # The dimensions sit immediately after the ship type. A type 5
        # is 424 bits, but the guard above only promises 240, so this
        # is checked separately rather than widened: a truncated
        # message should still give up the name it does carry.
        if len(b) >= 270:
            out["length"], out["beam"] = _dims(b, 240)
    elif t == 24 and len(b) >= 40:
        if _u(b, 38, 2) == 0:
            out["name"] = _txt(b, 40, 120)
        elif len(b) >= 48:
            out["ship_type"] = _u(b, 40, 8)
            # Part B is how Class B reports -- the sailing boats and
            # the small craft. Without it only the ships would ever
            # get a size, which is the half of the fleet that needs
            # it least.
            if len(b) >= 162:
                out["length"], out["beam"] = _dims(b, 132)
    else:
        return out if out.get("mmsi") else None
    # 181/91 are the "not available" sentinels; 0,0 is Null Island.
    if out.get("lat") is not None:
        if (abs(out["lat"]) > 90 or abs(out["lon"]) > 180
                or (out["lat"] == 0 and out["lon"] == 0)):
            out.pop("lat"), out.pop("lon")
    if out.get("sog") is not None and out["sog"] > 102.2:
        out.pop("sog")
    return out
