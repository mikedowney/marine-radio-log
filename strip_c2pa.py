#!/usr/bin/env python3
"""Remove C2PA content-credential blocks from JPEG files, in place.

Anything that reaches this machine through the chat transfer picks up
an APP11/JUMBF manifest -- about 5.7 kB saying a model provided the
file. For screenshots the operator took himself that is both wrong and
40 kB of noise in a public repository, so it comes off before the
images are published.

Lossless by construction: only whole APP11 segments whose payload is a
JUMBF box are dropped. Every other segment, and the entropy-coded scan
itself, is copied byte for byte, and the result is checked to decode
to the same pixels before the original is replaced.

  python3 strip_c2pa.py FILE [FILE...]
"""
import sys, os

APP11 = 0xEB
STANDALONE = set(range(0xD0, 0xD8)) | {0xD8, 0x01}


def strip(data):
    """-> (new_bytes, bytes_removed)."""
    if data[:2] != b'\xff\xd8':
        raise ValueError('not a JPEG')
    out = bytearray(data[:2])
    i, removed = 2, 0
    while i < len(data):
        if data[i] != 0xFF:
            out += data[i:]              # shouldn't happen; copy the rest
            break
        m = data[i + 1]
        if m in STANDALONE:
            out += data[i:i + 2]; i += 2; continue
        if m == 0xD9:                    # end of image
            out += data[i:]; break
        ln = int.from_bytes(data[i + 2:i + 4], 'big')
        seg = data[i:i + 2 + ln]
        if m == 0xDA:                    # start of scan: the rest is data
            out += data[i:]; break
        # APP11 carrying a JUMBF box is the content credential.
        if m == APP11 and data[i + 4:i + 6] == b'JP':
            removed += len(seg)
        else:
            out += seg
        i += 2 + ln
    return bytes(out), removed


def scan_of(data):
    """The entropy-coded image data, for an identical-pixels check."""
    i = 2
    while i < len(data) - 1:
        if data[i] != 0xFF:
            break
        m = data[i + 1]
        if m in STANDALONE:
            i += 2; continue
        if m == 0xDA:
            return data[i:]
        if m == 0xD9:
            break
        i += 2 + int.from_bytes(data[i + 2:i + 4], 'big')
    return None


def main(paths):
    for p in paths:
        raw = open(p, 'rb').read()
        try:
            new, removed = strip(raw)
        except ValueError as exc:
            print('%-26s skipped: %s' % (os.path.basename(p), exc))
            continue
        if not removed:
            print('%-26s clean already' % os.path.basename(p))
            continue
        if scan_of(new) != scan_of(raw) or scan_of(new) is None:
            print('%-26s REFUSED: image data would change' % os.path.basename(p))
            continue
        open(p, 'wb').write(new)
        print('%-26s %d -> %d bytes  (-%d)'
              % (os.path.basename(p), len(raw), len(new), removed))


if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
