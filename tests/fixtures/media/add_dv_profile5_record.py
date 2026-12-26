"""Add a Dolby Vision Profile 5 record to an HEVC MP4 whose index comes last (``generate.sh``)."""

import sys
from pathlib import Path

# Version 1.0, profile 5, level 1, with a reshaping stream and a base layer that nothing else can show.
RECORD = bytes([1, 0, 5 << 1, (1 << 3) | 0b101, 0]) + bytes(19)
CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd")

path = Path(sys.argv[1])
data = bytearray(path.read_bytes())
box = len(RECORD) + 8
entry = data.index(b"hvc1", data.index(b"stsd")) - 4
end = entry + int.from_bytes(data[entry : entry + 4], "big")
data[end:end] = box.to_bytes(4, "big") + b"dvcC" + RECORD
start = 0
for name in (*CONTAINERS, b"hvc1"):
    start = data.index(name, start)
    size = int.from_bytes(data[start - 4 : start], "big")
    data[start - 4 : start] = (size + box).to_bytes(4, "big")
path.write_bytes(data)
