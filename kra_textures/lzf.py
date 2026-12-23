"""Pure-Python LZF decompression.

Krita compresses each tile of layer pixel data with liblzf. There is no LZF
support in the standard library and Blender bundles no binding, so this is a
direct transcription of liblzf's decompressor.

Format: a control byte drives each step.
  ctrl < 32          literal run of (ctrl + 1) bytes
  ctrl >= 32         back-reference; length in the top 3 bits, high 5 bits of
                     the offset in the low 5 bits, next byte holds the low 8
                     bits of the offset. A length field of 7 means the real
                     length continues in an extra byte.
"""


class LzfError(Exception):
    pass


def decompress(src, expected_size):
    """Decompress ``src`` into exactly ``expected_size`` bytes.

    The caller always knows the output size (tile_w * tile_h * pixel_size),
    which lets us both preallocate and use the size as an integrity check.
    """
    src = memoryview(src)
    n = len(src)
    dst = bytearray(expected_size)
    ip = 0
    op = 0

    while ip < n:
        ctrl = src[ip]
        ip += 1

        if ctrl < 32:
            # Literal run.
            length = ctrl + 1
            if ip + length > n:
                raise LzfError(
                    f"literal run overruns input at {ip} (+{length} > {n})"
                )
            if op + length > expected_size:
                raise LzfError(
                    f"literal run overruns output at {op} (+{length} > "
                    f"{expected_size})"
                )
            dst[op:op + length] = src[ip:ip + length]
            ip += length
            op += length
            continue

        # Back-reference.
        length = ctrl >> 5
        ref = op - ((ctrl & 0x1F) << 8) - 1

        if length == 7:
            if ip >= n:
                raise LzfError("truncated extended length")
            length += src[ip]
            ip += 1

        if ip >= n:
            raise LzfError("truncated back-reference offset")
        ref -= src[ip]
        ip += 1

        length += 2

        if ref < 0:
            raise LzfError(f"back-reference before start of output ({ref})")
        if op + length > expected_size:
            raise LzfError(
                f"back-reference overruns output at {op} (+{length} > "
                f"{expected_size})"
            )

        if ref + length <= op:
            # Non-overlapping: a slice copy is far faster than byte-by-byte.
            dst[op:op + length] = dst[ref:ref + length]
            op += length
        else:
            # Overlapping run (this is how LZF encodes repeated bytes); it
            # must be copied one byte at a time to propagate correctly.
            for _ in range(length):
                dst[op] = dst[ref]
                op += 1
                ref += 1

    if op != expected_size:
        raise LzfError(f"decompressed {op} bytes, expected {expected_size}")
    return bytes(dst)
