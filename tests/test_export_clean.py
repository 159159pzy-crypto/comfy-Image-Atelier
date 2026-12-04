import io
import struct
import zlib

import pytest
from PIL import Image, ImageChops, ImageCms, ImageOps, PngImagePlugin

from anima_webui.export_clean import CleanImageError, CleanOutputLimitError, clean_image


SECRET = b"private-workflow-4897"


def encode(fmt, *, mode="RGB", size=(31, 17), **options):
    image = Image.new(mode, size)
    if mode in ("RGB", "RGBA"):
        image.putdata([
            ((18 * (x // 3)) % 256, 10 * y, 200) + ((0 if (x + y) % 3 == 0 else 255,) if mode == "RGBA" else ())
            for y in range(size[1]) for x in range(size[0])
        ])
    output = io.BytesIO()
    image.save(output, fmt, **options)
    return output.getvalue()


def clean(tmp_path, data, *, max_bytes=5_000_000, max_pixels=2_000_000):
    source, target = tmp_path / "source", tmp_path / "clean"
    source.write_bytes(data)
    mime = clean_image(source, target, max_pixels=max_pixels, max_bytes=max_bytes)
    assert source.read_bytes() == data
    return mime, target.read_bytes()


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png_chunks(data):
    offset = 8
    while offset < len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        yield kind, data[offset + 8:offset + 8 + length]
        offset += length + 12


def jpeg_app(marker, payload):
    return bytes((255, marker)) + struct.pack(">H", len(payload) + 2) + payload


def test_png_removes_all_ancillary_text_and_trailing_zlib_bytes(tmp_path):
    info = PngImagePlugin.PngInfo()
    info.add_text("prompt", SECRET.decode())
    info.add_text("parameters", SECRET.decode(), zip=True)
    info.add_itxt("workflow", SECRET.decode(), zip=True)
    info.add(b"pRiV", SECRET)
    info.add(b"gAMA", struct.pack(">I", 45455))
    original = encode("PNG", mode="RGBA", pnginfo=info)
    modified = original[:8] + b"".join(chunk(kind, data + SECRET if kind == b"IDAT" else data)
                                       for kind, data in png_chunks(original)) + SECRET
    mime, result = clean(tmp_path, modified)
    assert mime == "image/png" and SECRET not in result
    assert set(dict(png_chunks(result))) == {b"IHDR", b"gAMA", b"IDAT", b"IEND"}
    assert dict(png_chunks(result))[b"IDAT"] == dict(png_chunks(original))[b"IDAT"]
    with Image.open(io.BytesIO(original)) as a, Image.open(io.BytesIO(result)) as b:
        assert b.tobytes() == a.tobytes() and b.info == {"gamma": 0.45455}


def test_png_keeps_palette_alpha_and_16bit_samples(tmp_path):
    image = Image.new("P", (3, 1))
    image.putpalette([0, 0, 255, 128, 0, 0, 255, 255, 255])
    image.putdata([0, 1, 2])
    original = io.BytesIO()
    image.save(original, "PNG", transparency=bytes([0, 127, 255]))
    _, palette = clean(tmp_path, original.getvalue())
    with Image.open(io.BytesIO(palette)) as b:
        assert list(b.convert("RGBA").get_flattened_data()) == [(0, 0, 255, 0), (128, 0, 0, 127), (255, 255, 255, 255)]
    rgb16 = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
             + chunk(b"IDAT", zlib.compress(b"\0\x12\x34\x56\x78\x9a\xbc")) + chunk(b"IEND", b""))
    assert clean(tmp_path, rgb16)[1] == rgb16


def test_progressive_jpeg_drops_metadata_between_scans_and_thumbnail(tmp_path):
    original = encode("JPEG", progressive=True)
    first = original.index(b"\xff\xda")
    second = original.index(b"\xff\xda", first + 2)
    app = jpeg_app(0xED, b"Photoshop 3.0\0" + SECRET) + jpeg_app(0xFE, SECRET) + jpeg_app(0xEF, SECRET)
    # A real JFIF thumbnail is part of APP0. Only its display interpretation may survive.
    thumb = b"JFIF\0\x01\x01\0\0\x01\0\x01\x08\x01" + SECRET.ljust(24, b"!")
    modified = original[:2] + jpeg_app(0xE0, thumb) + original[20:second] + app + original[second:] + SECRET
    mime, result = clean(tmp_path, modified)
    assert mime == "image/jpeg"
    assert SECRET not in result
    with Image.open(io.BytesIO(original)) as old, Image.open(io.BytesIO(result)) as new:
        assert new.size == old.size
        assert max(high for _, high in ImageChops.difference(new, old).getextrema()) < 12


@pytest.mark.parametrize("progressive", [False, True])
def test_discards_jpeg_data_inside_final_entropy_scan(tmp_path, progressive):
    original = encode("JPEG", progressive=progressive)
    modified = original[:-2] + SECRET + original[-2:]
    result = clean(tmp_path, modified)[1]
    assert SECRET not in result
    if not progressive:
        assert result == original  # No extra lossy encode for ordinary baseline JPEGs.


def test_unused_palette_can_carry_private_bytes(tmp_path):
    im = Image.new("P", (8, 8))
    im.putpalette(b"\xff\0\0" + SECRET.ljust(21, b"\0"))
    out = io.BytesIO()
    im.save(out, "PNG")
    assert SECRET in out.getvalue()
    result = clean(tmp_path, out.getvalue())[1]
    assert SECRET not in result
    with Image.open(io.BytesIO(result)) as cleaned:
        assert cleaned.convert("RGB").getpixel((0, 0)) == (255, 0, 0)


def test_palette_with_missing_referenced_entry_fails(tmp_path):
    bad = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 3, 0, 0, 0))
           + chunk(b"PLTE", b"\0\0\0") + chunk(b"IDAT", zlib.compress(b"\0\x02")) + chunk(b"IEND", b""))
    with pytest.raises(CleanImageError, match="损坏"):
        clean(tmp_path, bad)


def test_clean_jpeg_drops_unreferenced_quantization_table(tmp_path):
    original = encode("JPEG")
    ghost = jpeg_app(0xDB, b"\x03" + SECRET.ljust(64, b"\x05"))
    _, result = clean(tmp_path, original[:2] + ghost + original[2:])
    assert SECRET not in result


@pytest.mark.parametrize("fmt", ["JPEG", "WEBP", "PNG"])
def test_xmp_orientation_uses_xml_namespace_ignoring_comments(tmp_path, fmt):
    xmp = (b'<rdf xmlns:t="http://ns.adobe.com/tiff/1.0/" t:Orientation="6">'
           b'<!-- example tiff:Orientation="1" --></rdf>')
    if fmt == "PNG":
        info = PngImagePlugin.PngInfo()
        info.add_itxt("XML:com.adobe.xmp", xmp.decode(), zip=True)
        original = encode(fmt, pnginfo=info)
    else:
        original = encode(fmt, xmp=xmp)
    _, result = clean(tmp_path, original)
    with Image.open(io.BytesIO(result)) as image:
        assert image.size == (17, 31)
    assert b"Orientation" not in result


@pytest.mark.parametrize("primary", [1, 12])
def test_png_keeps_sdr_cicp_signal_after_rotation(tmp_path, primary):
    exif = Image.Exif()
    exif[274] = 6
    original = encode("PNG", exif=exif)
    signal = bytes((primary, 13, 0, 1))
    original = original[:33] + chunk(b"cICP", signal) + original[33:]
    result = clean(tmp_path, original)[1]
    assert dict(png_chunks(result))[b"cICP"] == signal


@pytest.mark.parametrize(("lossless", "target"), [(True, b"VP8L"), (False, b"VP8 "), (False, b"ALPH")])
def test_discards_ignored_data_inside_webp_payloads(tmp_path, lossless, target):
    data = encode("WEBP", mode="RGBA", lossless=lossless, xmp=b"x")
    pos = 12
    parts = []
    while pos < len(data):
        kind, size = struct.unpack_from("<4sI", data, pos)
        payload = data[pos + 8:pos + 8 + size]
        if kind == target:
            payload += SECRET
        parts.append(struct.pack("<4sI", kind, len(payload)) + payload + (b"\0" if len(payload) % 2 else b""))
        pos += 8 + size + size % 2
    body = b"WEBP" + b"".join(parts)
    assert SECRET in body
    _, result = clean(tmp_path, b"RIFF" + struct.pack("<I", len(body)) + body)
    assert SECRET not in result
    with Image.open(io.BytesIO(data)) as original, Image.open(io.BytesIO(result)) as cleaned:
        assert cleaned.convert("RGBA").tobytes() == original.convert("RGBA").tobytes()


def test_out_of_srgb_gamut_fails_without_silent_clipping(tmp_path):
    # The ICC remains well-formed, with its red colorant moved outside sRGB.
    profile = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    count = struct.unpack_from(">I", profile, 128)[0]
    for i in range(count):
        name, offset, length = struct.unpack_from(">4sII", profile, 132 + 12 * i)
        if name == b"rXYZ":
            struct.pack_into(">i", profile, offset + 8, 55900)
            break
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, "PNG", icc_profile=bytes(profile))
    with pytest.raises(CleanImageError, match="色彩"):
        clean(tmp_path, out.getvalue())


@pytest.mark.parametrize("lossless", [True, False])
def test_webp_preserves_color_and_alpha_and_strips_private_chunks(tmp_path, lossless):
    original = encode("WEBP", mode="RGBA", lossless=lossless, xmp=SECRET)
    private = b"cust" + struct.pack("<I", len(SECRET)) + SECRET + (b"!" if len(SECRET) % 2 else b"")
    data = b"RIFF" + struct.pack("<I", len(original) - 8 + len(private)) + original[8:] + private + SECRET
    mime, result = clean(tmp_path, data)
    assert mime == "image/webp" and SECRET not in result and b"XMP " not in result
    with Image.open(io.BytesIO(original)) as source, Image.open(io.BytesIO(result)) as dest:
        assert dest.mode == source.mode == "RGBA"
        assert dest.tobytes() == source.tobytes()


@pytest.mark.parametrize("orientation", range(2, 9))
@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_orients_pixels_before_removing_exif(tmp_path, fmt, orientation):
    exif = Image.Exif()
    exif[274], exif[270] = orientation, SECRET.decode()
    data = encode(fmt, mode="RGB" if fmt == "JPEG" else "RGBA", exif=exif)
    _, result = clean(tmp_path, data)
    assert SECRET not in result
    with Image.open(io.BytesIO(data)) as source, Image.open(io.BytesIO(result)) as dest:
        assert not dest.getexif()
        with ImageOps.exif_transpose(source) as expected:
            assert dest.size == expected.size
            if fmt == "JPEG":
                assert max(high for low, high in ImageChops.difference(dest, expected).getextrema()) < 12
            else:
                assert dest.tobytes() == expected.tobytes()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_icc_is_transformed_without_echoing_private_tags(tmp_path, fmt):
    profile = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    # A profile's manufacturer and header can identify its source.
    profile[48:52] = b"PRIV"
    mode = "RGB" if fmt == "JPEG" else "RGBA"
    data = encode(fmt, mode=mode, icc_profile=bytes(profile))
    _, result = clean(tmp_path, data)
    assert b"PRIV" not in result
    with Image.open(io.BytesIO(data)) as source, Image.open(io.BytesIO(result)) as dest:
        assert "icc_profile" not in dest.info
        if fmt != "JPEG":
            assert dest.tobytes() == source.tobytes()


@pytest.mark.parametrize(("fmt", "reason"), [
    ("GIF", "仅支持"), ("bad_icc", "色彩"), ("wrong_icc", "色彩"), ("APNG", "静态"), ("animated_webp", "静态"),
    ("truncated_png", "损坏"), ("truncated_jpeg", "损坏"), ("truncated_webp", "损坏"), ("bad_crc", "损坏"),
    ("16bit_rotate", "色彩"), ("conflicting_orientation", "方向"), ("HDR", "色彩"),
])
def test_unsupported_or_damaged_never_publishes(tmp_path, fmt, reason):
    if fmt == "GIF":
        data = encode("GIF")
    elif fmt in {"bad_icc", "wrong_icc"}:
        profile = (b"defective profile" if fmt == "bad_icc"
                   else ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes())
        data = encode("PNG", icc_profile=profile)
    elif fmt in {"APNG", "animated_webp"}:
        data = encode("PNG" if fmt == "APNG" else "WEBP", save_all=True,
                      append_images=[Image.new("RGB", (31, 17), "lime")])
    elif fmt.startswith("truncated_"):
        data = encode(fmt.removeprefix("truncated_").upper())[:-5]
    elif fmt == "bad_crc":
        data = encode("PNG")[:-1] + b"x"
    elif fmt == "16bit_rotate":
        exif = Image.Exif()
        exif[274] = 6
        data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
                + chunk(b"eXIf", exif.tobytes()[6:]) + chunk(b"IDAT", zlib.compress(b"\0" * 7))
                + chunk(b"IEND", b""))
    elif fmt == "conflicting_orientation":
        exif = Image.Exif()
        exif[274] = 6
        data = encode("WEBP", exif=exif, xmp=b'<rdf tiff:Orientation="3"/>')
    else:
        original = encode("PNG")
        data = original[:33] + chunk(b"cICP", bytes((9, 16, 0, 1))) + original[33:]
    with pytest.raises(CleanImageError, match=reason):
        clean(tmp_path, data)
    assert not (tmp_path / "clean").exists()


def test_limits_apply_before_publication_and_after_reencoding(tmp_path):
    original = encode("PNG")
    with pytest.raises(CleanImageError, match="像素"):
        clean(tmp_path, original, max_pixels=32)
    with pytest.raises(CleanOutputLimitError, match="大小上限"):
        clean(tmp_path, original, max_bytes=10)
    exif = Image.Exif()
    exif[274] = 6
    jpeg = encode("JPEG", quality=10, exif=exif)
    with pytest.raises(CleanOutputLimitError):
        clean(tmp_path, jpeg, max_bytes=len(jpeg))
    assert not (tmp_path / "clean").exists()
