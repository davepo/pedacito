"""Pure-Python QR Code (Model 2) encoder and SVG renderer.

No third-party dependency is required: this module builds a real QR symbol
(byte mode, Reed-Solomon error correction, mask selection) and renders it as a
compact, scalable SVG. It is used by the one-click "Pair Phone" flow, where
the QR payload is an address-only URL -- never a token, secret or pairing code.
"""

from __future__ import annotations

__all__ = ["svg_for", "qr_matrix", "encode_matrix"]

# Error-correction level M is a good balance between density and scan
# reliability for short URLs on a phone screen.
_ECL = "M"

_EC_CODEWORDS_PER_BLOCK = {
    "L": (0, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18),
    "M": (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26),
    "Q": (0, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24),
    "H": (0, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28),
}
_NUM_EC_BLOCKS = {
    "L": (0, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4),
    "M": (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5),
    "Q": (0, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8),
    "H": (0, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8),
}
_ALIGNMENT_POSITIONS = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}
_FORMAT_ECL_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}
_MAX_VERSION = 10


def _rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(len(result)):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < len(result):
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _gf_mul(x: int, y: int) -> int:
    z = 0
    while y:
        if y & 1:
            z ^= x
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
        y >>= 1
    return z


def _num_raw_data_modules(version: int) -> int:
    result = (16 * version + 128) * version + 64
    if version >= 2:
        num_align = version // 7 + 2
        result -= (25 * num_align - 10) * num_align - 55
        if version >= 7:
            result -= 36
    return result


def _capacity(version: int, ecl: str) -> tuple[int, int, int]:
    """Return ``(data_codewords, ec_per_block, num_blocks)`` for a version."""
    total_codewords = _num_raw_data_modules(version) // 8
    ec_per_block = _EC_CODEWORDS_PER_BLOCK[ecl][version]
    num_blocks = _NUM_EC_BLOCKS[ecl][version]
    data_codewords = total_codewords - ec_per_block * num_blocks
    return data_codewords, ec_per_block, num_blocks


def _select_version(num_bytes: int, ecl: str) -> int:
    for version in range(1, _MAX_VERSION + 1):
        data_codewords, _ec, _blocks = _capacity(version, ecl)
        count_bits = 8 if version <= 9 else 16
        needed_bits = 4 + count_bits + 8 * num_bytes
        if needed_bits <= data_codewords * 8:
            return version
    raise ValueError(
        f"text is too long for a QR symbol (max {_MAX_VERSION} version): "
        f"{num_bytes} bytes")


def _encode_codewords(data: bytes, version: int, ecl: str) -> list[int]:
    data_codewords, ec_per_block, num_blocks = _capacity(version, ecl)
    capacity_bits = data_codewords * 8
    bits: list[int] = []

    def append_bits(value: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((value >> shift) & 1)

    append_bits(0b0100, 4)                      # byte mode
    append_bits(len(data), 8 if version <= 9 else 16)
    for byte in data:
        append_bits(byte, 8)
    if len(bits) > capacity_bits:
        raise ValueError("data does not fit selected QR version")
    bits.extend([0] * min(4, capacity_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for offset in range(0, len(bits), 8):
        value = 0
        for bit in bits[offset:offset + 8]:
            value = (value << 1) | bit
        codewords.append(value)
    pad = (0xEC, 0x11)
    index = 0
    while len(codewords) < data_codewords:
        codewords.append(pad[index % 2])
        index += 1

    divisor = _rs_divisor(ec_per_block)
    short_len = data_codewords // num_blocks
    num_short_blocks = num_blocks - (data_codewords % num_blocks)
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    cursor = 0
    for index in range(num_blocks):
        length = short_len + (0 if index < num_short_blocks else 1)
        block = codewords[cursor:cursor + length]
        cursor += length
        blocks.append(block)
        ec_blocks.append(_rs_remainder(block, divisor))

    result: list[int] = []
    max_data_len = max(len(block) for block in blocks)
    for i in range(max_data_len):
        for block in blocks:
            if i < len(block):
                result.append(block[i])
    max_ec_len = max(len(block) for block in ec_blocks)
    for i in range(max_ec_len):
        for block in ec_blocks:
            if i < len(block):
                result.append(block[i])
    return result


def _format_bits_bits(ecl: str, mask: int) -> int:
    data = (_FORMAT_ECL_BITS[ecl] << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


class _MatrixBuilder:
    def __init__(self, version: int) -> None:
        self.version = version
        self.size = 17 + 4 * version
        self.matrix = [[-1] * self.size for _ in range(self.size)]
        self.is_func = [[False] * self.size for _ in range(self.size)]

    def set_func(self, x: int, y: int, dark: bool) -> None:
        if 0 <= x < self.size and 0 <= y < self.size:
            self.matrix[y][x] = 1 if dark else 0
            self.is_func[y][x] = True

    def _draw_finder(self, x0: int, y0: int) -> None:
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                xx, yy = x0 + dx, y0 + dy
                if 0 <= xx < self.size and 0 <= yy < self.size:
                    dark = (
                        0 <= dx <= 6 and 0 <= dy <= 6
                        and (dx in (0, 6) or dy in (0, 6)
                             or (2 <= dx <= 4 and 2 <= dy <= 4))
                    )
                    self.set_func(xx, yy, dark)

    def _draw_timing(self) -> None:
        for i in range(8, self.size - 8):
            self.set_func(6, i, i % 2 == 0)
            self.set_func(i, 6, i % 2 == 0)

    def _draw_alignment(self) -> None:
        positions = _ALIGNMENT_POSITIONS.get(self.version, ())
        last = len(positions) - 1
        for i, x in enumerate(positions):
            for j, y in enumerate(positions):
                if (i == 0 and j == 0) or (i == 0 and j == last) \
                        or (i == last and j == 0):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        dark = max(abs(dx), abs(dy)) != 1
                        self.set_func(x + dx, y + dy, dark)

    def _draw_format(self, mask: int, target=None) -> None:
        matrix = self.matrix if target is None else target
        bits = _format_bits_bits(_ECL, mask)

        def bit(i: int) -> int:
            return (bits >> i) & 1

        def put(x: int, y: int, value: int) -> None:
            matrix[y][x] = value
            if target is None:
                self.is_func[y][x] = True

        for i in range(6):
            put(8, i, bit(i))
        put(8, 7, bit(6))
        put(8, 8, bit(7))
        put(7, 8, bit(8))
        for i in range(9, 15):
            put(14 - i, 8, bit(i))
        for i in range(8):
            put(self.size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            put(8, self.size - 15 + i, bit(i))
        put(8, self.size - 8, 1)                 # dark module

    def _draw_version(self) -> None:
        if self.version < 7:
            return
        bits = _version_bits(self.version)
        for i in range(18):
            bit = (bits >> i) & 1
            a = self.size - 11 + i % 3
            b = i // 3
            self.set_func(a, b, bool(bit))
            self.set_func(b, a, bool(bit))

    def _draw_function_patterns(self) -> None:
        self._draw_timing()
        self._draw_finder(0, 0)
        self._draw_finder(self.size - 7, 0)
        self._draw_finder(0, self.size - 7)
        self._draw_alignment()
        self._draw_format(0)
        self._draw_version()

    def _draw_codewords(self, codewords: list[int]) -> None:
        bit_index = 0
        total_bits = len(codewords) * 8
        right = self.size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(self.size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = (self.size - 1 - vert) if upward else vert
                    if not self.is_func[y][x] and bit_index < total_bits:
                        byte = codewords[bit_index >> 3]
                        self.matrix[y][x] = (byte >> (7 - (bit_index & 7))) & 1
                        bit_index += 1
            right -= 2
        # Any remainder modules are light before masking.
        for y in range(self.size):
            for x in range(self.size):
                if self.matrix[y][x] == -1:
                    self.matrix[y][x] = 0

    def build(self, codewords: list[int]) -> list[list[int]]:
        self._draw_function_patterns()
        self._draw_codewords(codewords)
        best = None
        best_score = None
        for mask in range(8):
            candidate = [row[:] for row in self.matrix]
            for y in range(self.size):
                for x in range(self.size):
                    if not self.is_func[y][x] and _mask_bit(mask, x, y):
                        candidate[y][x] ^= 1
            self._draw_format(mask, target=candidate)
            score = _penalty(candidate)
            if best_score is None or score < best_score:
                best_score = score
                best = candidate
        assert best is not None
        return best


def _mask_bit(mask: int, x: int, y: int) -> bool:
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (y // 2 + x // 3) % 2 == 0
    if mask == 5:
        return (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _penalty(matrix: list[list[int]]) -> int:
    n = len(matrix)
    score = 0
    for y in range(n):
        run = 1
        for x in range(1, n):
            if matrix[y][x] == matrix[y][x - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    for x in range(n):
        run = 1
        for y in range(1, n):
            if matrix[y][x] == matrix[y - 1][x]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    for y in range(n - 1):
        for x in range(n - 1):
            color = matrix[y][x]
            if matrix[y][x + 1] == color and matrix[y + 1][x] == color \
                    and matrix[y + 1][x + 1] == color:
                score += 3
    pattern_a = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pattern_b = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for y in range(n):
        row = tuple(matrix[y])
        for i in range(n - 10):
            seg = row[i:i + 11]
            if seg == pattern_a or seg == pattern_b:
                score += 40
    for x in range(n):
        col = tuple(matrix[y][x] for y in range(n))
        for i in range(n - 10):
            seg = col[i:i + 11]
            if seg == pattern_a or seg == pattern_b:
                score += 40
    dark = sum(sum(row) for row in matrix)
    total = n * n
    score += (abs(dark * 20 - total * 10) // total) * 10
    return score


def qr_matrix(text: str, *, ecc: str = _ECL) -> list[list[int]]:
    """Return the QR module matrix (1 = dark) for `text` (byte mode)."""
    if ecc not in _FORMAT_ECL_BITS:
        raise ValueError(f"unknown error correction level {ecc!r}")
    data = str(text).encode("utf-8")
    version = _select_version(len(data), ecc)
    codewords = _encode_codewords(data, version, ecc)
    return _MatrixBuilder(version).build(codewords)


def encode_matrix(text: str, *, ecc: str = _ECL) -> list[list[int]]:
    """Alias for :func:`qr_matrix`."""
    return qr_matrix(text, ecc=ecc)


def svg_for(text: str, *, border: int = 4, scale: int = 8) -> str:
    """Render `text` as a real QR code SVG string.

    The SVG has a white quiet zone (``border`` modules), crisp dark modules and
    no external references. Its accessible label is a generic "QR code" so no
    payload text (which may contain a hostname) is duplicated in the markup.
    """
    matrix = qr_matrix(text)
    n = len(matrix)
    border = max(0, int(border))
    scale = max(1, int(scale))
    dimension = (n + 2 * border) * scale
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{dimension}" '
        f'height="{dimension}" viewBox="0 0 {dimension} {dimension}" '
        'role="img" aria-label="QR code" shape-rendering="crispEdges">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
    ]
    path: list[str] = []
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if not dark:
                continue
            rx = (x + border) * scale
            ry = (y + border) * scale
            path.append(f"M{rx} {ry}h{scale}v{scale}h-{scale}z")
    if path:
        parts.append(f'<path d="{"".join(path)}" fill="#000000"/>')
    parts.append("</svg>")
    return "".join(parts)
