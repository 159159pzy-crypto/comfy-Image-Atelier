"""Build and verify a static image with only display/codec data in its container."""

from __future__ import annotations

import errno
import hashlib
import io
import mmap
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from PIL import Image, ImageChops, ImageCms, PngImagePlugin


class CleanImageError(ValueError):
    """A controlled message suitable for the export report."""


class CleanOutputLimitError(CleanImageError):
    """The encoded file exceeded the space reserved by the caller."""


_BROKEN = "图片已损坏或容器结构无效"
_COLOR = "无法安全处理这张图片的色彩配置"
_ANIMATED = "抹除元数据仅支持静态单帧图片"
_ORIENTATION = "无法安全确定图片的显示方向"
_PNG = b"\x89PNG\r\n\x1a\n"
_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_BLOCK = 256 * 1024
_PROFILE_LIMIT = 4 * 1024 * 1024
_TIFF_ORIENTATION = "{http://ns.adobe.com/tiff/1.0/}Orientation"
_NEXT_JPEG_MARKER = re.compile(b"\xff(?=[^\x00\xd0-\xd7\xff])")
_JFIF = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
_TRANSPOSE = (
    None, None, Image.Transpose.FLIP_LEFT_RIGHT, Image.Transpose.ROTATE_180,
    Image.Transpose.FLIP_TOP_BOTTOM, Image.Transpose.TRANSPOSE, Image.Transpose.ROTATE_270,
    Image.Transpose.TRANSVERSE, Image.Transpose.ROTATE_90,
)


class _LimitedWriter:
    # Do not expose fileno(): Pillow's encoders would bypass the byte limit.
    def __init__(self, stream: BinaryIO, limit: int):
        self.stream, self.limit, self.size = stream, limit, 0

    def write(self, data: bytes) -> None:
        if self.size + len(data) > self.limit:
            raise CleanOutputLimitError("清洁副本超过可用的导出大小上限")
        self.stream.write(data)
        self.size += len(data)

    def flush(self) -> None:
        self.stream.flush()


@dataclass
class _Display:
    fmt: str
    width: int = 0
    height: int = 0
    orientation: int = 0
    profile: bytes | None = None
    exif_color: int = 1
    reencode: bool = False
    png_depth: int = 0
    png_color: dict[bytes, bytes] = field(default_factory=dict)

    def dimensions(self, width: int, height: int, max_pixels: int) -> None:
        if width < 1 or height < 1:
            raise CleanImageError(_BROKEN)
        if width * height > max_pixels:
            raise CleanImageError(f"清洁解码超过 {max_pixels:,} 像素上限")
        self.width, self.height = width, height

    def set_orientation(self, value: int) -> None:
        if value not in range(1, 9) or self.orientation not in (0, value):
            raise CleanImageError(_ORIENTATION)
        self.orientation = value

    def exif(self, data: bytes) -> None:
        # Inspect only TIFF IFD0 Orientation and the Exif IFD ColorSpace.
        # Never ask a decoder to unpack the removed thumbnails or private IFDs.
        data = data.removeprefix(b"Exif\x00\x00")
        if data[:4] == b"II*\x00":
            endian = "<"
        elif data[:4] == b"MM\x00*":
            endian = ">"
        else:
            raise CleanImageError(_BROKEN)

        def entries(offset: int):
            count = struct.unpack_from(endian + "H", data, offset)[0]
            if offset < 8 or offset + 2 + count * 12 + 4 > len(data):
                raise CleanImageError(_BROKEN)
            for i in range(count):
                pos = offset + 2 + 12 * i
                tag, kind, length = struct.unpack_from(endian + "HHI", data, pos)
                yield tag, kind, length, pos + 8

        sub_ifd = None
        for tag, kind, length, pos in entries(struct.unpack_from(endian + "I", data, 4)[0]):
            if tag == 274:
                if (kind, length) != (3, 1):
                    raise CleanImageError(_ORIENTATION)
                self.set_orientation(struct.unpack_from(endian + "H", data, pos)[0])
            elif tag == 34665:
                if (kind, length) != (4, 1):
                    raise CleanImageError(_COLOR)
                sub_ifd = struct.unpack_from(endian + "I", data, pos)[0]
        if sub_ifd is not None:
            for tag, kind, length, pos in entries(sub_ifd):
                if tag == 40961:
                    if (kind, length) != (3, 1):
                        raise CleanImageError(_COLOR)
                    self.exif_color = struct.unpack_from(endian + "H", data, pos)[0]

    def xmp(self, data: bytes) -> None:
        # The namespace URI identifies the TIFF property, independently of the
        # prefix chosen by the writer. Do not interpret comments or prompt text.
        flat = data.replace(b"\0", b"")
        if b"Orientation" not in flat:
            return
        if b"<!DOCTYPE" in flat:
            raise CleanImageError(_ORIENTATION)
        try:
            root = ET.fromstring(data)
        except ET.ParseError as error:
            raise CleanImageError(_ORIENTATION) from error
        for element in root.iter():
            value = element.text if element.tag == _TIFF_ORIENTATION else element.get(_TIFF_ORIENTATION)
            if value is not None:
                value = value.strip()
                if len(value) != 1 or value not in "12345678":
                    raise CleanImageError(_ORIENTATION)
                self.set_orientation(int(value))


def _inflate(data: bytes, limit: int, error: str) -> bytes:
    try:
        decoder = zlib.decompressobj()
        value = decoder.decompress(data, limit + 1)
        if len(value) <= limit and decoder.eof and not decoder.unused_data:
            return value
    except zlib.error:
        pass
    raise CleanImageError(error)


def _png_chunk(write, name: bytes, data: bytes) -> None:
    write(struct.pack(">I", len(data)) + name)
    write(data)
    write(struct.pack(">I", zlib.crc32(data, zlib.crc32(name))))


def _png_text(meta: _Display, name: bytes, data: bytes) -> None:
    # Standard XMP and ImageMagick raw EXIF are the text profiles that can
    # change the displayed orientation. Discard ordinary text without inflating it.
    key, sep, rest = data.partition(b"\0")
    if not sep or key not in (b"XML:com.adobe.xmp", b"Raw profile type exif"):
        return
    if name == b"iTXt":
        compressed, method = rest[:2]
        if compressed not in (0, 1) or method != 0:
            raise CleanImageError(_BROKEN)
        _, _, rest = rest[2:].split(b"\0", 2)
        if compressed:
            rest = _inflate(rest, _PROFILE_LIMIT, _ORIENTATION)
    elif name == b"zTXt":
        if rest[:1] != b"\0":
            raise CleanImageError(_BROKEN)
        rest = _inflate(rest[1:], _PROFILE_LIMIT, _ORIENTATION)
    if key == b"XML:com.adobe.xmp":
        meta.xmp(rest)
    else:
        if len(rest) > _PROFILE_LIMIT:
            raise CleanImageError(_ORIENTATION)
        meta.exif(bytes.fromhex(b"".join(rest.splitlines()[3:]).decode("ascii")))


def _png(data: mmap.mmap, write, max_pixels: int) -> _Display:
    meta = _Display("PNG")
    pos, seen, last = 8, set(), b""
    colors = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    remaining = palette_size = color = 0
    decoder = zlib.decompressobj()
    write(_PNG)
    while pos + 12 <= len(data):
        length, name = struct.unpack_from(">I4s", data, pos)
        start, end = pos + 8, pos + 8 + length
        if end + 4 > len(data) or (not seen and name != b"IHDR") or not re.fullmatch(b"[A-Za-z]{4}", name):
            raise CleanImageError(_BROKEN)
        with memoryview(data)[start:end] as payload:
            if struct.unpack_from(">I", data, end)[0] != zlib.crc32(payload, zlib.crc32(name)):
                raise CleanImageError(_BROKEN)
        if name in {b"IHDR", b"PLTE", b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT"} and name in seen:
            raise CleanImageError(_BROKEN)
        if name in {b"acTL", b"fcTL", b"fdAT"}:
            raise CleanImageError(_ANIMATED)
        if name == b"IHDR":
            if length != 13:
                raise CleanImageError(_BROKEN)
            width, height, depth, color, method, filter_, interlace = struct.unpack_from(">IIBBBBB", data, start)
            meta.dimensions(width, height, max_pixels)
            meta.png_depth = depth
            if depth not in colors.get(color, ()) or method or filter_ or interlace not in (0, 1):
                raise CleanImageError(_BROKEN)
            passes = ((0, 0, 1, 1),) if not interlace else (
                (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
                (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
            )
            for x, y, dx, dy in passes:
                if x < width and y < height:
                    samples = (width - x + dx - 1) // dx * channels[color]
                    remaining += ((samples * depth + 7) // 8 + 1) * ((height - y + dy - 1) // dy)
            write(data[pos:end + 4])
        elif name == b"IDAT":
            if (b"IDAT" in seen and last != b"IDAT") or (color == 3 and b"PLTE" not in seen):
                raise CleanImageError(_BROKEN)
            # PNG readers may ignore stale buffer contents after zlib EOF inside IDAT.
            # Feed bounded slices, retain only the actual compressed stream.
            cursor = start
            while cursor < end and not decoder.eof:
                chunk = data[cursor:min(cursor + _BLOCK, end)]
                pending = chunk
                while pending and not decoder.eof:
                    output = decoder.decompress(pending, min(_BLOCK, remaining + 1))
                    remaining -= len(output)
                    if remaining < 0:
                        raise CleanImageError(_BROKEN)
                    pending = decoder.unconsumed_tail
                consumed = len(chunk) - len(decoder.unused_data)
                if consumed:
                    _png_chunk(write, b"IDAT", chunk[:consumed])
                cursor += len(chunk)
        elif name == b"IEND":
            if length or b"IDAT" not in seen or not decoder.eof or remaining:
                raise CleanImageError(_BROKEN)
            _png_chunk(write, name, b"")
            return meta
        elif name in (b"PLTE", b"tRNS"):
            if b"IDAT" in seen:
                raise CleanImageError(_BROKEN)
            if name == b"PLTE":
                if length % 3 or not 1 <= length // 3 <= 256 or color in (0, 4):
                    raise CleanImageError(_BROKEN)
                palette_size = length // 3
                if color == 3:
                    if palette_size > 2 ** meta.png_depth:
                        raise CleanImageError(_BROKEN)
                    write(data[pos:end + 4])
            else:
                if not ((color == 3 and 0 < length <= palette_size) or (color == 0 and length == 2)
                        or (color == 2 and length == 6)):
                    raise CleanImageError(_BROKEN)
                write(data[pos:end + 4])
        elif name in (b"gAMA", b"cHRM", b"sRGB", b"sBIT"):
            if b"PLTE" in seen or b"IDAT" in seen:
                raise CleanImageError(_COLOR)
            expected = {b"gAMA": 4, b"cHRM": 32, b"sRGB": 1, b"sBIT": (3 if color == 3 else channels[color])}
            if length != expected[name]:
                raise CleanImageError(_COLOR)
            profile = data[start:end]
            if ((name == b"sRGB" and profile[0] > 3) or (name == b"gAMA" and not any(profile))
                    or (name == b"sBIT" and any(not 1 <= n <= (8 if color == 3 else meta.png_depth) for n in profile))):
                raise CleanImageError(_COLOR)
            if name == b"cHRM":
                values = struct.unpack(">8I", profile)
                if any(y == 0 or x + y > 100000 for x, y in zip(values[::2], values[1::2])):
                    raise CleanImageError(_COLOR)
            meta.png_color[name] = profile
            write(data[pos:end + 4])
        elif name == b"iCCP":
            if b"IDAT" in seen or b"PLTE" in seen or length > _PROFILE_LIMIT:
                raise CleanImageError(_COLOR)
            label, sep, compressed = data[start:end].partition(b"\x00")
            if not (sep and 1 <= len(label) <= 79 and compressed[:1] == b"\x00"):
                raise CleanImageError(_COLOR)
            meta.profile = _inflate(compressed[1:], _PROFILE_LIMIT, _COLOR)
        elif name == b"cICP":
            signal = data[start:end] if length == 4 else b""
            if (name in meta.png_color or b"PLTE" in seen or b"IDAT" in seen
                    or signal not in (b"\x01\x0d\x00\x01", b"\x0c\x0d\x00\x01")):
                raise CleanImageError(_COLOR)
            meta.png_color[name] = signal
            write(data[pos:end + 4])
        elif name in (b"mDCV", b"cLLI"):
            raise CleanImageError(_COLOR)
        elif name == b"eXIf":
            if length > _PROFILE_LIMIT:
                raise CleanImageError(_ORIENTATION)
            meta.exif(data[start:end])
        elif name in (b"tEXt", b"iTXt", b"zTXt"):
            head = data[start:min(end, start + 80)].partition(b"\0")[0]
            if head in (b"XML:com.adobe.xmp", b"Raw profile type exif"):
                if length > _PROFILE_LIMIT:
                    raise CleanImageError(_ORIENTATION)
                _png_text(meta, name, data[start:end])
        elif name[0] & 32 == 0:
            raise CleanImageError(_BROKEN)
        # Track only standardized singleton/order markers, never every private chunk name.
        if name in (b"IHDR", b"PLTE", b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT", b"IDAT"):
            seen.add(name)
        pos, last = end + 4, name
    raise CleanImageError(_BROKEN)


def _jpeg_tables(payload: bytes, specs: dict, *, huffman: bool) -> bool:
    pos = 0
    replaced = False
    while pos < len(payload):
        selector = payload[pos]
        if selector & 15 > 3 or selector >> 4 > 1:
            raise CleanImageError(_BROKEN)
        key = selector if huffman else selector & 15
        replaced |= key in specs
        pos += 1
        if huffman:
            counts = payload[pos:pos + 16]
            end = pos + 16 + sum(counts)
            if len(counts) != 16 or not 0 < sum(counts) <= 256:
                raise CleanImageError(_BROKEN)
            specs[key] = (counts, payload[pos + 16:end])
        else:
            end = pos + 64 * (1 + (selector >> 4))
            specs[key] = None
        if end > len(payload):
            raise CleanImageError(_BROKEN)
        pos = end
    return replaced


def _huffman_lookup(spec) -> array:
    # Expand canonical codes once per table; coefficient scanning takes one
    # array lookup per symbol, without constructing per-pixel Python objects.
    counts, symbols = spec
    table = array("H", [0]) * 65536
    code = index = 0
    for bits, count in enumerate(counts, 1):
        repeat = 1 << (16 - bits)
        for _ in range(count):
            if code >= (1 << bits) - 1:
                raise CleanImageError(_BROKEN)
            start = code * repeat
            table[start:start + repeat] = array("H", [bits << 8 | symbols[index]]) * repeat
            index += 1
            code += 1
        code <<= 1
    return table


def _baseline_end(data: mmap.mmap, start: int, end: int, blocks: list, mcus: int) -> int:
    """Validate a baseline scan and report the end of its last encoded block."""
    encoded = data[start:end]
    raw = encoded.replace(b"\xff\x00", b"\xff") + b"\0\0\0"
    bit = 0
    total = (len(raw) - 3) * 8

    def symbol(table):
        nonlocal bit
        byte = bit >> 3
        if bit >= total:
            raise CleanImageError(_BROKEN)
        window = (raw[byte] << 16) | (raw[byte + 1] << 8) | raw[byte + 2]
        entry = table[(window >> (8 - (bit & 7))) & 65535]
        if not entry:
            raise CleanImageError(_BROKEN)
        bit += entry >> 8
        return entry & 255

    for _ in range(mcus):
        for dc, ac in blocks:
            size = symbol(dc)
            if size > 11:
                raise CleanImageError(_BROKEN)
            bit += size
            coefficient = 1
            while coefficient < 64:
                value = symbol(ac)
                if value == 0:
                    break
                if value == 240:
                    coefficient += 16
                else:
                    size = value & 15
                    if not 1 <= size <= 10:
                        raise CleanImageError(_BROKEN)
                    coefficient += (value >> 4) + 1
                    bit += size
                if coefficient > 64:
                    raise CleanImageError(_BROKEN)
    if bit > total:
        raise CleanImageError(_BROKEN)
    used = (bit + 7) // 8
    padding = (1 << (-bit % 8)) - 1
    if raw[used - 1] & padding != padding:
        raise CleanImageError(_BROKEN)
    return start + used + raw.count(b"\xff", 0, used)


def _jpeg(data: mmap.mmap, write, max_pixels: int) -> _Display:
    meta = _Display("JPEG")
    pieces: dict[int, bytes] = {}
    count = total_profile = 0
    pos, scanned = 2, False
    components, huffman, quantization = {}, {}, {}
    referenced_quant, referenced_huff = set(), set()
    baseline = False
    write(b"\xff\xd8")
    while pos + 1 < len(data):
        if data[pos] != 255:
            raise CleanImageError(_BROKEN)
        while pos < len(data) and data[pos] == 255:
            pos += 1
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            if not scanned or not meta.width:
                raise CleanImageError(_BROKEN)
            write(b"\xff\xd9")
            # Unreferenced tables can contain arbitrary bytes invisible to a decoder.
            if referenced_quant != quantization.keys() or referenced_huff != huffman.keys():
                meta.reencode = True
            if pieces:
                if len(pieces) != count:
                    raise CleanImageError(_COLOR)
                meta.profile = b"".join(pieces[n] for n in range(1, count + 1))
            return meta
        length = struct.unpack_from(">H", data, pos)[0]
        end = pos + length
        if length < 2 or end > len(data):
            raise CleanImageError(_BROKEN)
        segment = data[pos + 2:end]
        if marker in (0xC0, 0xC1, 0xC2):
            if meta.width or len(segment) < 6 or len(segment) != 6 + 3 * segment[5]:
                raise CleanImageError(_BROKEN)
            height, width = struct.unpack_from(">HH", segment, 1)
            meta.dimensions(width, height, max_pixels)
            baseline = marker == 0xC0
            for i in range(6, len(segment), 3):
                index, sampling, q = segment[i:i + 3]
                h, v = sampling >> 4, sampling & 15
                if index in components or h not in range(1, 5) or v not in range(1, 5):
                    raise CleanImageError(_BROKEN)
                components[index] = (h, v)
                referenced_quant.add(q)
        if marker in (0xC4, 0xDB):
            replaced = _jpeg_tables(segment, huffman if marker == 0xC4 else quantization, huffman=marker == 0xC4)
            if replaced or scanned:
                meta.reencode = True
        if marker == 0xDD:
            if len(segment) != 2:
                raise CleanImageError(_BROKEN)
            if segment != b"\0\0":
                meta.reencode = True
        if marker in (0xC0, 0xC1, 0xC2, 0xC4, 0xDB, 0xDD, 0xDA):
            write(bytes((255, marker)) + data[pos:end])
        elif marker == 0xE0 and segment.startswith(b"JFIF\0"):
            if len(segment) < 14:
                raise CleanImageError(_BROKEN)
            write(_JFIF)
        elif marker == 0xEE and segment.startswith(b"Adobe"):
            if len(segment) < 12 or segment[11] > 2:
                raise CleanImageError(_COLOR)
            write(b"\xff\xee\x00\x0eAdobe\x00\x64\x00\x00\x00\x00" + segment[11:12])
        elif marker == 0xE1 and segment.startswith(b"Exif\0\0"):
            meta.exif(segment)
        elif marker == 0xE1 and segment.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
            meta.xmp(segment.split(b"\0", 1)[1])
        elif marker == 0xE2 and segment.startswith(b"ICC_PROFILE\0"):
            if len(segment) < 15:
                raise CleanImageError(_COLOR)
            seq, n = segment[12:14]
            total_profile += len(segment) - 14
            if not 1 <= seq <= n or count not in (0, n) or seq in pieces or total_profile > _PROFILE_LIMIT:
                raise CleanImageError(_COLOR)
            pieces[seq], count = segment[14:], n
        elif marker == 0xE2 and segment.startswith(b"MPF\0"):
            raise CleanImageError(_ANIMATED)
        elif not (0xE0 <= marker <= 0xEF or marker == 0xFE):
            raise CleanImageError(_BROKEN)
        pos = end
        if marker == 0xDA:
            if not meta.width or not segment or not segment[0] or len(segment) != 4 + segment[0] * 2:
                raise CleanImageError(_BROKEN)
            match = _NEXT_JPEG_MARKER.search(data, pos)
            if match is None:
                raise CleanImageError(_BROKEN)
            scan_end = match.start()
            selectors = dict(zip(segment[1:-3:2], segment[2:-3:2]))
            if (not baseline or meta.reencode or scanned or components.keys() != selectors.keys()
                    or segment[-3:] != b"\0\x3f\0"):
                # Pillow exposes no consumed-byte boundary for progressive/refinement
                # or restart scans. Decode those streams, then re-encode their pixels.
                meta.reencode = True
            else:
                tables = {key: _huffman_lookup(spec) for key, spec in huffman.items()}
                max_h = max(h for h, _ in components.values())
                max_v = max(v for _, v in components.values())
                blocks = []
                for index, table in selectors.items():
                    h, v = components[index]
                    referenced_huff.update((table >> 4, 16 + (table & 15)))
                    blocks.extend([(tables[table >> 4], tables[16 + (table & 15)])]
                                  * (h * v if len(components) > 1 else 1))
                if len(components) == 1:
                    max_h = max_v = 1
                mcus = ((meta.width + 8 * max_h - 1) // (8 * max_h)
                        * ((meta.height + 8 * max_v - 1) // (8 * max_v)))
                scan_end = _baseline_end(data, pos, scan_end, blocks, mcus)
            for start in range(pos, scan_end, _BLOCK):
                write(data[start:min(start + _BLOCK, scan_end)])
            pos, scanned = match.start(), True
    raise CleanImageError(_BROKEN)


def _webp(data: mmap.mmap, write, max_pixels: int) -> _Display:
    # libwebp reports decoded pixels but not how many bytes of each VP8/VP8L
    # or ALPH payload it consumed. Re-encode once, losslessly, with exact alpha.
    meta = _Display("WEBP", reencode=True)
    size = struct.unpack_from("<I", data, 4)[0] + 8
    if size > len(data) or size < 20:
        raise CleanImageError(_BROKEN)
    spans = []
    canvas = None
    flags = 0
    pos, seen = 12, set()
    while pos + 8 <= size:
        name, length = struct.unpack_from("<4sI", data, pos)
        start, end = pos + 8, pos + 8 + length
        if end + length % 2 > size:
            raise CleanImageError(_BROKEN)
        if name in (b"ANIM", b"ANMF"):
            raise CleanImageError(_ANIMATED)
        if name in (b"VP8X", b"ALPH", b"VP8 ", b"VP8L", b"ICCP", b"EXIF", b"XMP "):
            if name in seen:
                raise CleanImageError(_BROKEN)
            seen.add(name)
        if name == b"VP8X":
            if length != 10 or pos != 12:
                raise CleanImageError(_BROKEN)
            flags = data[start]
            if flags & 2:
                raise CleanImageError(_ANIMATED)
            canvas = (1 + int.from_bytes(data[start + 4:start + 7], "little"),
                      1 + int.from_bytes(data[start + 7:end], "little"))
            meta.dimensions(*canvas, max_pixels)
        elif name in (b"VP8 ", b"VP8L", b"ALPH"):
            if (name == b"ALPH" and (not canvas or spans)) or len(spans) >= 2:
                raise CleanImageError(_BROKEN)
            spans.append((pos, end, length))
            if name == b"VP8 ":
                if length < 10 or data[start + 3:start + 6] != b"\x9d\x01\x2a":
                    raise CleanImageError(_BROKEN)
                w, h = struct.unpack_from("<HH", data, start + 6)
                meta.dimensions(w & 0x3fff, h & 0x3fff, max_pixels)
            elif name == b"VP8L":
                if length < 5 or data[start] != 47:
                    raise CleanImageError(_BROKEN)
                bits = struct.unpack_from("<I", data, start + 1)[0]
                meta.dimensions((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1, max_pixels)
        elif name in (b"ICCP", b"EXIF", b"XMP "):
            if length > _PROFILE_LIMIT:
                raise CleanImageError(_COLOR if name == b"ICCP" else _ORIENTATION)
            value = data[start:end]
            if name == b"ICCP":
                meta.profile = value
            elif name == b"EXIF":
                meta.exif(value)
            else:
                meta.xmp(value)
        pos = end + length % 2
    if (pos != size or len(seen & {b"VP8 ", b"VP8L"}) != 1 or (b"ALPH" in seen and b"VP8 " not in seen)
            or (canvas and canvas != (meta.width, meta.height))):
        raise CleanImageError(_BROKEN)
    if bool(flags & 32) != (meta.profile is not None):
        raise CleanImageError(_COLOR)
    # The compact container suffices unless lossy pixels have a separate ALPH chunk.
    extra = b""
    if b"ALPH" in seen:
        extra = (b"VP8X\x0a\0\0\0\x10\0\0\0" + (meta.width - 1).to_bytes(3, "little")
                 + (meta.height - 1).to_bytes(3, "little"))
    riff_size = 4 + len(extra) + sum(end - pos + length % 2 for pos, end, length in spans)
    write(b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + extra)
    for pos, end, length in spans:
        for start in range(pos, end, _BLOCK):
            write(data[start:min(start + _BLOCK, end)])
        if length % 2:
            write(b"\0")
    return meta


def _structure(path: Path, write, max_pixels: int) -> _Display:
    with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if data[:8] == _PNG:
            return _png(data, write, max_pixels)
        if data[:2] == b"\xff\xd8":
            return _jpeg(data, write, max_pixels)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp(data, write, max_pixels)
        raise CleanImageError("抹除元数据仅支持静态 PNG、JPEG 和 WebP 图片")


def _convert_profile(image: Image.Image, profile: bytes) -> Image.Image:
    try:
        if len(profile) < 132 or int.from_bytes(profile[:4], "big") != len(profile) or profile[36:40] != b"acsp":
            raise CleanImageError(_COLOR)
        source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
        space = source.profile.xcolor_space.strip()
        mode = {"RGB": "RGB", "GRAY": "L", "CMYK": "CMYK"}.get(space)
        if ((mode == "RGB" and image.mode not in {"RGB", "RGBA", "P", "PA"})
                or (mode == "L" and image.mode not in {"L", "LA", "1"})
                or (mode == "CMYK" and image.mode != "CMYK") or mode is None):
            raise CleanImageError(_COLOR)
        target, lab = ImageCms.createProfile("sRGB"), ImageCms.createProfile("LAB")
        with image.convert(mode) as color:
            rgb = ImageCms.profileToProfile(color, source, target, outputMode="RGB")
            # Compare the source and standardized appearance in CIELAB. A wide
            # gamut image may clip in sRGB even when LittleCMS reports success.
            intent = ImageCms.Intent.RELATIVE_COLORIMETRIC
            src_lab = ImageCms.buildTransform(source, lab, mode, "LAB", renderingIntent=intent)
            dst_lab = ImageCms.buildTransform(target, lab, "RGB", "LAB", renderingIntent=intent)
            for box in _strips(color):
                with color.crop(box) as old, rgb.crop(box) as new:
                    with ImageCms.applyTransform(old, src_lab) as a, ImageCms.applyTransform(new, dst_lab) as b:
                        with ImageChops.difference(a, b) as delta:
                            # Allow 8-bit rounding (Lab L* has 255 steps across 0..100).
                            if any(high > tol for (_, high), tol in zip(delta.getextrema(), (4, 3, 3))):
                                rgb.close()
                                raise CleanImageError(_COLOR)
        if "A" in image.getbands() or "transparency" in image.info:
            with image.convert("RGBA") as rgba, rgba.getchannel("A") as alpha:
                rgb.putalpha(alpha)
        return rgb
    except (ImageCms.PyCMSError, OSError, ValueError) as error:
        raise CleanImageError(_COLOR) from error


def _strips(image: Image.Image):
    height = max(1, _BLOCK // image.width)
    for top in range(0, image.height, height):
        yield (0, top, image.width, min(image.height, top + height))


def _palette_padding(path: Path, image: Image.Image) -> None:
    """Zero unused palette entries and reset their alpha without changing any pixel."""
    usage = image.histogram()
    with path.open("r+b") as file, mmap.mmap(file.fileno(), 0) as data:
        pos = 8
        while True:
            length, name = struct.unpack_from(">I4s", data, pos)
            if name == b"IDAT":
                return
            if name in (b"PLTE", b"tRNS"):
                size, neutral = (3, b"\0\0\0") if name == b"PLTE" else (1, b"\xff")
                start, end = pos + 8, pos + 8 + length
                if name == b"PLTE" and any(usage[length // 3:]):
                    raise CleanImageError(_BROKEN)
                for index in range(length // size):
                    if not usage[index]:
                        entry = start + index * size
                        data[entry:entry + size] = neutral
                data[end:end + 4] = struct.pack(">I", zlib.crc32(data[start:end], zlib.crc32(name)))
            pos += length + 12


def _verify_pixels(expected: Image.Image, actual: Image.Image, fmt: str) -> None:
    # Palette indices can be renumbered by an encoder. Compare displayed samples,
    # including all alpha and fully transparent RGB values, in bounded strips.
    if "A" in expected.getbands() or "transparency" in expected.info:
        mode = "RGBA"
    else:
        mode = expected.mode if expected.mode in ("L", "CMYK", "I;16", "I;16B") else "RGB"
    for box in _strips(expected):
        with expected.crop(box) as left, actual.crop(box) as right:
            with left.convert(mode) as a, right.convert(mode) as b:
                if fmt != "JPEG":
                    if a.tobytes() != b.tobytes():
                        raise CleanImageError("清洁副本未通过像素或透明度校验")
                else:
                    with ImageChops.difference(a, b) as delta:
                        # A high-quality 4:4:4 JPEG can differ by rounding. Reject a
                        # channel whose mean-square error exceeds 4 sample levels RMS.
                        for channel in delta.split():
                            with channel:
                                summed = sum(count * i * i for i, count in enumerate(channel.histogram()))
                                if summed > 16 * channel.width * channel.height:
                                    raise CleanImageError("清洁副本未通过色彩校验")


def _prepare_pixels(path: Path, meta: _Display) -> tuple[Image.Image | None, dict]:
    if ((meta.profile is not None and meta.png_color.keys() & {b"sRGB", b"cICP"})
            or (b"sRGB" in meta.png_color and meta.png_color.get(b"cICP", b"\x01")[0] != 1)
            or (meta.exif_color != 1 and meta.profile is None)):
        raise CleanImageError(_COLOR)
    with Image.open(path, formats=[meta.fmt]) as source:
        if source.size != (meta.width, meta.height) or getattr(source, "n_frames", 1) != 1:
            raise CleanImageError(_BROKEN)
        source.load()
        if meta.fmt == "PNG" and source.mode == "P":
            _palette_padding(path, source)
        transform = _TRANSPOSE[meta.orientation]
        if meta.profile is None and transform is None and not meta.reencode:
            return None, {}
        if meta.png_depth == 16 and (meta.profile is not None or source.mode not in {"I;16", "I;16B"}
                                    or "transparency" in source.info):
            # Pillow would silently reduce 16-bit multichannel samples to eight bits.
            raise CleanImageError(_COLOR)
        if meta.profile is not None:
            pixels = _convert_profile(source, meta.profile)
        elif "transparency" in source.info or source.mode == "P":
            pixels = source.convert("RGBA")
        else:
            pixels = source.copy()
        if transform is not None:
            with pixels:
                pixels = pixels.transpose(transform)
        pixels.info.clear()
        options = {}
        if meta.fmt == "PNG":
            pnginfo = PngImagePlugin.PngInfo()
            if meta.profile is not None:
                pnginfo.add(b"sRGB", b"\x00")
            else:
                for name, value in meta.png_color.items():
                    if name != b"sBIT" or source.mode == pixels.mode:
                        pnginfo.add(name, value)
            options["pnginfo"] = pnginfo
        elif meta.fmt == "JPEG":
            options.update(quality=97, subsampling=0)
        elif meta.fmt == "WEBP":
            options.update(lossless=True, exact=True, method=3)
        return pixels, options


def clean_image(source: Path, destination: Path, *, max_pixels: int, max_bytes: int) -> str:
    """Write to an unpublished, caller-owned path. Both writes enforce its reservation."""
    if source.resolve() == destination.resolve():
        raise ValueError("清洁副本需要独立的临时路径")
    completed = False
    pixels = None
    try:
        with destination.open("wb") as stream:
            meta = _structure(source, _LimitedWriter(stream, max_bytes).write, max_pixels)
        pixels, options = _prepare_pixels(destination, meta)
        expected = (meta.width, meta.height)
        if pixels is not None:
            with destination.open("wb") as stream:
                expected = pixels.size
                pixels.save(_LimitedWriter(stream, max_bytes), format=meta.fmt, **options)
        # Require the entire output to already be in the clean container grammar.
        canonical = hashlib.sha256()
        result = _structure(destination, canonical.update, max_pixels)
        with destination.open("rb") as stream:
            if (result.fmt != meta.fmt or (result.fmt == "JPEG" and result.reencode)
                    or (result.width, result.height) != expected
                    or canonical.digest() != hashlib.file_digest(stream, "sha256").digest()):
                raise CleanImageError("清洁副本未通过容器校验")
        with Image.open(destination, formats=[meta.fmt]) as check:
            if check.size != expected or getattr(check, "n_frames", 1) != 1:
                raise CleanImageError("清洁副本未通过显示校验")
            check.load()
            if pixels is not None:
                _verify_pixels(pixels, check, meta.fmt)
        if meta.fmt == "PNG":
            wanted = ({b"sRGB": b"\0"} if meta.profile is not None else dict(meta.png_color))
            if pixels is not None and "pnginfo" in options:
                wanted = {name: value for name, value, *_ in options["pnginfo"].chunks}
            if result.png_color != wanted:
                raise CleanImageError("清洁副本未通过色彩校验")
        completed = True
        return _MIME[meta.fmt]
    except CleanImageError:
        raise
    except OSError as error:
        if (error.errno in {errno.ENOSPC, errno.EIO, errno.EACCES, errno.EPERM, errno.ENOENT,
                            getattr(errno, "EDQUOT", 122)} or getattr(error, "winerror", None) == 112):
            # Filesystem errors (e.g. ENOSPC) are retryable service failures.
            # Pillow typically raises OSError without errno on a damaged image.
            raise
        raise CleanImageError(_BROKEN) from error
    except (ValueError, IndexError, KeyError, SyntaxError, OverflowError, struct.error,
            zlib.error, Image.DecompressionBombError) as error:
        raise CleanImageError(_BROKEN) from error
    finally:
        if pixels is not None:
            pixels.close()
        if not completed:
            destination.unlink(missing_ok=True)
