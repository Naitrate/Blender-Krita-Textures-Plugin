"""Decode individual Krita layers into RGBA8 buffers.

Layer pixel data lives at ``<docname>/layers/<filename>`` inside the .kra and
uses Krita's tiled format:

    VERSION 2
    TILEWIDTH 64
    TILEHEIGHT 64
    PIXELSIZE 4
    DATA <tile count>
    <x>,<y>,LZF,<nbytes>\\n<nbytes bytes>
    ...

``x``/``y`` are absolute pixel offsets in image space, not tile indices. The
first byte of each tile payload is a flag: 1 = LZF compressed, 0 = stored raw.

Within a decompressed tile the samples are **planar** — the whole first
channel for every pixel, then the whole second, and so on — rather than
interleaved. Krita also stores 8-bit RGBA as BGRA. Both of those are verified
empirically by tests/test_layers.py rather than taken on trust.

Only tiles that contain something are written, so sparse layers are cheap;
cost scales with painted area, not canvas size.
"""

import re
import struct
import zlib

from . import lzf

try:
    import numpy as np
except ImportError:  # standalone use outside Blender
    np = None

# No '^' anchor: match() is given an explicit pos, and '^' would only ever
# match at the true start of the buffer.
TILE_HEADER_RE = re.compile(rb"(-?\d+),(-?\d+),(\w+),(\d+)\n")

# pixel_size -> (label, sample_bytes, channel_count, dest_order)
# dest_order maps destination RGBA index -> source plane index.
PIXEL_LAYOUTS = {
    4: ("RGBA 8-bit", 1, 4, (2, 1, 0, 3)),   # stored BGRA
    2: ("Grayscale 8-bit", 1, 2, (0, 0, 0, 1)),
    8: ("RGBA 16-bit", 2, 4, (2, 1, 0, 3)),  # stored BGRA, 16-bit samples
}

UNSUPPORTED = {
    5: "CMYK 8-bit",
    10: "CMYK 16-bit",
    16: "RGBA 32-bit float",
    32: "RGBA 32-bit float (high precision)",
}


class LayerError(Exception):
    pass


def parse_header(data):
    """Read the text header. Returns (info dict, offset of first tile)."""
    fields = {}
    pos = 0
    for _ in range(5):
        end = data.find(b"\n", pos)
        if end == -1:
            raise LayerError("truncated layer header")
        line = data[pos:end]
        pos = end + 1
        parts = line.split(b" ", 1)
        if len(parts) != 2:
            raise LayerError(f"malformed header line: {line!r}")
        fields[parts[0].decode("ascii", "replace")] = parts[1]

    try:
        info = {
            "version": int(fields["VERSION"]),
            "tile_w": int(fields["TILEWIDTH"]),
            "tile_h": int(fields["TILEHEIGHT"]),
            "pixel_size": int(fields["PIXELSIZE"]),
            "tile_count": int(fields["DATA"]),
        }
    except (KeyError, ValueError) as exc:
        raise LayerError(f"bad layer header: {exc}") from exc

    if info["version"] != 2:
        raise LayerError(f"unsupported layer version {info['version']}")
    if info["tile_w"] <= 0 or info["tile_h"] <= 0:
        raise LayerError("nonsensical tile dimensions")
    return info, pos


def iter_tiles(data):
    """Yield (x, y, raw_pixels) for every tile, decompressing as needed."""
    info, pos = parse_header(data)
    tw, th, ps = info["tile_w"], info["tile_h"], info["pixel_size"]
    expected = tw * th * ps

    for index in range(info["tile_count"]):
        m = TILE_HEADER_RE.match(data, pos)
        if not m:
            raise LayerError(
                f"malformed tile header for tile {index} at offset {pos}: "
                f"{bytes(data[pos:pos + 32])!r}"
            )
        x, y, codec, nbytes = (
            int(m.group(1)), int(m.group(2)),
            m.group(3).decode("ascii"), int(m.group(4)),
        )
        pos = m.end()
        payload = data[pos:pos + nbytes]
        if len(payload) != nbytes:
            raise LayerError(f"tile {index} truncated")
        pos += nbytes

        if codec != "LZF":
            raise LayerError(f"unsupported tile codec {codec!r}")
        if nbytes < 1:
            raise LayerError(f"tile {index} has no payload")

        flag, body = payload[0], payload[1:]
        if flag == 1:
            pixels = lzf.decompress(body, expected)
        elif flag == 0:
            if len(body) != expected:
                raise LayerError(
                    f"raw tile {index} is {len(body)} bytes, expected {expected}"
                )
            pixels = bytes(body)
        else:
            raise LayerError(f"tile {index} has unknown compression flag {flag}")

        yield x, y, pixels


def describe_pixel_size(pixel_size):
    if pixel_size in PIXEL_LAYOUTS:
        return PIXEL_LAYOUTS[pixel_size][0]
    return UNSUPPORTED.get(pixel_size, f"unknown ({pixel_size} bytes/pixel)")


def default_pixel_rgba(raw, pixel_size, order=None):
    """Convert a ``.defaultpixel`` blob to an RGBA8 tuple.

    This is the value of every tile Krita never allocated, and it is *not*
    always transparent — a background fill layer is commonly stored as zero
    tiles with an opaque white default pixel. Treating it as transparent
    would silently drop such a layer entirely.
    """
    if pixel_size not in PIXEL_LAYOUTS:
        return (0, 0, 0, 0)
    if order is None:
        order = PIXEL_LAYOUTS[pixel_size][3]
    _label, sample_bytes, channels, _ = PIXEL_LAYOUTS[pixel_size]

    if not raw or len(raw) < channels * sample_bytes:
        return (0, 0, 0, 0)

    if sample_bytes == 2:
        samples = [raw[c * 2 + 1] for c in range(channels)]
    else:
        samples = [raw[c] for c in range(channels)]
    return tuple(samples[src] for src in order)


def _deplanarize(tile, tile_w, tile_h, pixel_size, order):
    """Planar tile samples -> interleaved RGBA8 bytes."""
    label, sample_bytes, channels, _ = PIXEL_LAYOUTS[pixel_size]
    npix = tile_w * tile_h

    if sample_bytes == 2:
        # 16-bit little-endian; keep the high byte.
        if np is not None:
            arr = np.frombuffer(tile, dtype="<u2").reshape(channels, npix)
            planes = [(arr[c] >> 8).astype(np.uint8) for c in range(channels)]
        else:
            planes = [
                bytes(tile[c * npix * 2 + 1:(c + 1) * npix * 2:2])
                for c in range(channels)
            ]
    else:
        if np is not None:
            arr = np.frombuffer(tile, dtype=np.uint8).reshape(channels, npix)
            planes = [arr[c] for c in range(channels)]
        else:
            planes = [
                tile[c * npix:(c + 1) * npix] for c in range(channels)
            ]

    if np is not None:
        out = np.empty((npix, 4), dtype=np.uint8)
        for dest, src in enumerate(order):
            out[:, dest] = planes[src]
        return out.tobytes()

    out = bytearray(npix * 4)
    for dest, src in enumerate(order):
        out[dest::4] = planes[src]
    return bytes(out)


def decode_layer(data, canvas_w, canvas_h, order=None, default_pixel=None):
    """Assemble a layer's tiles into an interleaved RGBA8 canvas buffer.

    Returns (buffer, stats). Tiles are clipped to the canvas; Krita keeps
    whole tiles even when they hang off the edge.
    """
    info, _ = parse_header(data)
    ps = info["pixel_size"]
    if ps not in PIXEL_LAYOUTS:
        raise LayerError(
            f"{describe_pixel_size(ps)} layers are not supported yet. Use the "
            "flattened composite for this document."
        )

    tw, th = info["tile_w"], info["tile_h"]
    if order is None:
        order = PIXEL_LAYOUTS[ps][3]

    fill = default_pixel_rgba(default_pixel, ps, order)

    if np is not None:
        canvas = np.empty((canvas_h, canvas_w, 4), dtype=np.uint8)
        canvas[:, :] = fill
    else:
        canvas = bytearray(bytes(fill) * (canvas_w * canvas_h))

    placed = clipped = 0
    for x, y, tile in iter_tiles(data):
        rgba = _deplanarize(tile, tw, th, ps, order)

        # Intersect the tile with the canvas.
        sx0 = max(0, -x)
        sy0 = max(0, -y)
        sx1 = min(tw, canvas_w - x)
        sy1 = min(th, canvas_h - y)
        if sx0 >= sx1 or sy0 >= sy1:
            clipped += 1
            continue
        if sx0 or sy0 or sx1 != tw or sy1 != th:
            clipped += 1

        if np is not None:
            block = np.frombuffer(rgba, dtype=np.uint8).reshape(th, tw, 4)
            canvas[y + sy0:y + sy1, x + sx0:x + sx1] = block[sy0:sy1, sx0:sx1]
        else:
            row_bytes = (sx1 - sx0) * 4
            for row in range(sy0, sy1):
                src = (row * tw + sx0) * 4
                dst = ((y + row) * canvas_w + (x + sx0)) * 4
                canvas[dst:dst + row_bytes] = rgba[src:src + row_bytes]
        placed += 1

    buf = canvas.tobytes() if np is not None else bytes(canvas)
    stats = {
        "tiles": info["tile_count"],
        "placed": placed,
        "clipped": clipped,
        "pixel_size": ps,
        "format": describe_pixel_size(ps),
    }
    return buf, stats


def composite_over(stack, width, height):
    """Alpha-over a bottom-first list of (rgba_bytes, opacity) buffers.

    Used to flatten a group layer ("folder") into one image. Straight,
    non-premultiplied alpha in and out, matching what Blender expects of an
    image datablock.

    Verified against Krita's own mergedimage.png in tests/test_layers.py:
    compositing every visible paint layer this way reproduces Krita's
    composite for >99.8% of pixels byte-exactly, the remainder differing by
    rounding on antialiased edges.
    """
    if np is None:
        raise LayerError(
            "Flattening group layers needs numpy, which Blender bundles."
        )
    if not stack:
        return bytes(width * height * 4)

    acc_rgb = np.zeros((height, width, 3), dtype=np.float32)
    acc_a = np.zeros((height, width), dtype=np.float32)

    for buf, opacity in stack:
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(height, width, 4)
        s_rgb = arr[:, :, :3].astype(np.float32) / 255.0
        s_a = arr[:, :, 3].astype(np.float32) / 255.0 * float(opacity)

        out_a = s_a + acc_a * (1.0 - s_a)
        # Guard the divide where both source and destination are clear.
        safe = np.maximum(out_a, 1e-6)[:, :, None]
        acc_rgb = (
            s_rgb * s_a[:, :, None]
            + acc_rgb * (acc_a * (1.0 - s_a))[:, :, None]
        ) / safe
        acc_a = out_a

    out = np.empty((height, width, 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(acc_rgb * 255.0 + 0.5, 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip(acc_a * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out.tobytes()


def write_png(path, width, height, rgba):
    """Write interleaved RGBA8 bytes as a PNG.

    Blender can only load images from disk, and we deliberately avoid a
    dependency on an image library, so this emits the minimal chunk set.
    """
    if len(rgba) != width * height * 4:
        raise LayerError(
            f"buffer is {len(rgba)} bytes, expected {width * height * 4}"
        )

    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag, payload):
        body = tag + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )

    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(png)
    import os
    os.replace(tmp, path)
    return path
