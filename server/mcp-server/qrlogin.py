#!/usr/bin/env python3
"""NetEase Cloud Music QR code login, cookie refresh, and protected web login UI.

Zero third-party dependencies: includes a compact ISO/IEC 18004 QR Code encoder
(Byte mode, Error Correction Level L, Versions 1-10) for terminal and SVG output.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse

from oauth import OAuthError, _evict_failed_login_slot, _sign, _verify, normalize_rate_limit_key

_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _valid_cookie_token(name: str, value: str) -> bool:
    return (
        bool(name)
        and bool(value)
        and bool(_COOKIE_NAME_RE.fullmatch(name))
        and value.isascii()
        and all(0x20 <= ord(ch) <= 0x7E and ch != ";" for ch in value)
    )

# --- Pure-Python QR Code encoder (ISO/IEC 18004, Byte mode, EC Level L, V1-V10) ---

# (version, total_data_codewords, ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data)
_QR_VERSIONS_L = (
    (1, 19, 7, 1, 19, 0, 0),
    (2, 34, 10, 1, 34, 0, 0),
    (3, 55, 15, 1, 55, 0, 0),
    (4, 80, 20, 1, 80, 0, 0),
    (5, 108, 26, 1, 108, 0, 0),
    (6, 136, 18, 2, 68, 0, 0),
    (7, 156, 20, 2, 78, 0, 0),
    (8, 194, 24, 2, 97, 0, 0),
    (9, 232, 30, 2, 116, 0, 0),
    (10, 274, 18, 2, 68, 2, 69),
)

_ALIGN_CENTERS = {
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


def _gf_mul(a: int, b: int) -> int:
    res = 0
    while b:
        if b & 1:
            res ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
        b >>= 1
    return res


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        next_poly = [0] * (len(poly) + 1)
        for i, coeff in enumerate(poly):
            next_poly[i] ^= coeff
            next_poly[i + 1] ^= _gf_mul(coeff, root)
        poly = next_poly
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _format_bits_l(mask: int) -> int:
    # EC level L = 0b01; 5-bit payload = (01 << 3) | mask.
    data = (0b01 << 3) | mask
    rem = data << 10
    for bit in range(14, 9, -1):
        if rem & (1 << bit):
            rem ^= 0x537 << (bit - 10)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for bit in range(17, 11, -1):
        if rem & (1 << bit):
            rem ^= 0x1F25 << (bit - 12)
    return (version << 12) | rem


def _qr_penalty(grid: list[list[int]]) -> int:
    size = len(grid)
    score = 0
    # Rule 1: adjacent modules of same color in row/column.
    for line in grid:
        run = 1
        for x in range(1, size):
            if line[x] == line[x - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    for x in range(size):
        run = 1
        for y in range(1, size):
            if grid[y][x] == grid[y - 1][x]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    # Rule 2: 2x2 blocks of same color.
    for y in range(size - 1):
        row0, row1 = grid[y], grid[y + 1]
        for x in range(size - 1):
            c = row0[x]
            if c == row0[x + 1] == row1[x] == row1[x + 1]:
                score += 3
    # Rule 3: finder-like patterns 10111010000 or 00001011101.
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for y in range(size):
        row = grid[y]
        for x in range(size - 10):
            seg = tuple(row[x:x + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for x in range(size):
        col = [grid[y][x] for y in range(size)]
        for y in range(size - 10):
            seg = tuple(col[y:y + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    # Rule 4: dark module balance.
    dark = sum(sum(row) for row in grid)
    percent = (dark * 100) // (size * size)
    score += min(abs(percent - 50) // 5, abs(percent + 1 - 50) // 5) * 10
    return score


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def encode_qr(text: str | bytes) -> list[list[int]]:
    """Encode UTF-8 text into a 2D QR module matrix (1 = dark, 0 = light)."""
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    spec = None
    for candidate in _QR_VERSIONS_L:
        ver, data_cw = candidate[0], candidate[1]
        count_bits = 8 if ver < 10 else 16
        needed_bits = 4 + count_bits + len(raw) * 8
        if needed_bits <= data_cw * 8:
            spec = candidate
            break
    if spec is None:
        raise ValueError("QR payload is too large (max 271 bytes)")

    ver, data_cw, ec_len, g1_cnt, g1_len, g2_cnt, g2_len = spec
    size = ver * 4 + 17

    # 1. Build bit stream: Byte mode (0100) + length + payload + terminator + pad.
    bits: list[int] = [0, 1, 0, 0]
    count_bits = 8 if ver < 10 else 16
    for shift in range(count_bits - 1, -1, -1):
        bits.append((len(raw) >> shift) & 1)
    for byte in raw:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    total_data_bits = data_cw * 8
    bits.extend([0] * min(4, total_data_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    codewords = [
        sum(bits[i + b] << (7 - b) for b in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_toggle = 0
    while len(codewords) < data_cw:
        codewords.append(0xEC if pad_toggle == 0 else 0x11)
        pad_toggle ^= 1

    # 2. Split into blocks, compute Reed-Solomon EC, and interleave.
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, length in ((g1_cnt, g1_len), (g2_cnt, g2_len)):
        for _ in range(count):
            blk = codewords[pos:pos + length]
            pos += length
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for idx in range(max_data_len):
        for blk in data_blocks:
            if idx < len(blk):
                interleaved.append(blk[idx])
    for idx in range(ec_len):
        for blk in ec_blocks:
            interleaved.append(blk[idx])

    stream_bits: list[int] = []
    for byte in interleaved:
        for shift in range(7, -1, -1):
            stream_bits.append((byte >> shift) & 1)

    # 3. Place function patterns and reserve format/version areas.
    base = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            base[r][c] = val
            func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(r, c, 1)
                else:
                    set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for i in range(8, size - 8):
        set_func(6, i, 1 - (i % 2))
        set_func(i, 6, 1 - (i % 2))

    centers = _ALIGN_CENTERS[ver]
    finder_corners = {(6, 6), (6, centers[-1]), (centers[-1], 6)} if centers else set()
    for cr in centers:
        for cc in centers:
            if (cr, cc) in finder_corners:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_func(cr + dr, cc + dc, val)

    # Reserve format info modules + dark module.
    for i in range(9):
        if i != 6:
            set_func(8, i, 0)
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
        set_func(size - 1 - i, 8, 0)
    set_func(size - 8, 8, 1)

    if ver >= 7:
        vbits = _version_bits(ver)
        for i in range(18):
            bit = (vbits >> i) & 1
            r, c = i // 3, size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # 4. Place data + EC bits in standard upward/downward 2-column zigzag.
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[row][c]:
                    base[row][c] = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    # 5. Evaluate all 8 masks and pick the lowest penalty.
    best_grid: list[list[int]] | None = None
    best_score = 1 << 30
    for mask in range(8):
        grid = [row[:] for row in base]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_bit(mask, r, c):
                    grid[r][c] ^= 1
        fbits = _format_bits_l(mask)
        # Copy 1: around top-left finder.
        coords1 = (
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        )
        # Copy 2: bottom-left (bits 0..6) and top-right (bits 7..14).
        coords2 = (
            (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
            (size - 5, 8), (size - 6, 8), (size - 7, 8),
            (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
            (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
        )
        for i in range(15):
            bit = (fbits >> (14 - i)) & 1
            r1, c1 = coords1[i]
            r2, c2 = coords2[i]
            grid[r1][c1] = bit
            grid[r2][c2] = bit
        score = _qr_penalty(grid)
        if score < best_score:
            best_score = score
            best_grid = grid
    assert best_grid is not None
    return best_grid


def render_qr_terminal(matrix: list[list[int]], border: int = 2) -> str:
    """Render a QR matrix with Unicode half-blocks (black modules on white quiet zone)."""
    size = len(matrix)
    padded = (
        [[0] * (size + 2 * border) for _ in range(border)]
        + [[0] * border + row + [0] * border for row in matrix]
        + [[0] * (size + 2 * border) for _ in range(border)]
    )
    lines = []
    # Pair consecutive rows into half-block glyphs. Invert vs dark terminals:
    # print dark-module ink using spaces/blocks over a light background when
    # ANSI is supported, or standard inverted blocks (white=\u2588, black=' ')
    # which scan reliably on dark terminal backgrounds.
    height = len(padded)
    width = len(padded[0])
    for y in range(0, height, 2):
        top = padded[y]
        bot = padded[y + 1] if y + 1 < height else [0] * width
        row_chars = []
        for x in range(width):
            # In a typical dark terminal, bright foreground = light module (0),
            # background = dark module (1).
            t_light = top[x] == 0
            b_light = bot[x] == 0
            if t_light and b_light:
                row_chars.append("█")
            elif t_light and not b_light:
                row_chars.append("▀")
            elif not t_light and b_light:
                row_chars.append("▄")
            else:
                row_chars.append(" ")
        lines.append("".join(row_chars))
    return "\n".join(lines)


def render_qr_svg(matrix: list[list[int]], scale: int = 6, border: int = 4) -> str:
    """Render a QR matrix as a crisp self-contained SVG (works under strict CSP)."""
    size = len(matrix)
    dim = (size + 2 * border) * scale
    rects = []
    for y, row in enumerate(matrix):
        x = 0
        while x < size:
            if row[x]:
                start = x
                while x < size and row[x]:
                    x += 1
                rx = (start + border) * scale
                ry = (y + border) * scale
                rw = (x - start) * scale
                rects.append(f"M{rx} {ry}h{rw}v{scale}h-{rw}z")
            else:
                x += 1
    path_data = "".join(rects)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" role="img" aria-label="网易云音乐扫码登录二维码">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{path_data}" fill="#000000"/>'
        "</svg>"
    )


# --- Cookie parsing, merging, and atomic .env persistence ---

def parse_set_cookies(set_cookie_headers: list[str] | None, raw_cookie: str = "") -> dict[str, str]:
    """Extract active root-path NetEase cookies from Set-Cookie headers (and optional cookie string)."""
    jar: dict[str, str] = {}
    for header in set_cookie_headers or ():
        parts = [p.strip() for p in str(header).split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        name, _, value = parts[0].partition("=")
        name, value = name.strip(), value.strip()
        if not _valid_cookie_token(name, value):
            continue
        attrs: dict[str, str] = {}
        for attr in parts[1:]:
            ak, sep, av = attr.partition("=")
            attrs[ak.strip().lower()] = av.strip() if sep else ""
        # Skip deleted/expired cookies.
        max_age = attrs.get("max-age")
        if max_age is not None:
            try:
                if int(max_age) <= 0:
                    continue
            except ValueError:
                pass
        # Skip narrow path-scoped telemetry cookies (e.g. /api/clientlog) or foreign domains.
        path = attrs.get("path", "/")
        if path not in ("", "/"):
            continue
        domain = attrs.get("domain", "").lstrip(".").lower()
        if domain and domain != "music.163.com" and not domain.endswith(".music.163.com"):
            continue
        jar[name] = value
    if raw_cookie:
        for part in str(raw_cookie).split(";"):
            k, sep, v = part.strip().partition("=")
            k, v = k.strip(), v.strip()
            if sep and _valid_cookie_token(k, v) and k.lower() not in {
                "path", "domain", "expires", "max-age", "httponly", "secure", "samesite"
            }:
                jar.setdefault(k, v)
    return jar


def merge_cookie_jar(existing_raw: str, updates: dict[str, str]) -> str:
    """Merge refreshed/new cookies into an existing cookie string."""
    jar: dict[str, str] = {}
    raw = (existing_raw or "").strip()
    if raw and "=" not in raw:
        raw = "MUSIC_U=" + raw
    for part in raw.split(";"):
        k, sep, v = part.strip().partition("=")
        k, v = k.strip(), v.strip()
        if sep and _valid_cookie_token(k, v):
            jar[k] = v
    for k, v in updates.items():
        if isinstance(k, str) and isinstance(v, str) and _valid_cookie_token(k.strip(), v.strip()):
            jar[k.strip()] = v.strip()
    # Put MUSIC_U and __csrf first for readability.
    ordered = []
    for key in ("MUSIC_U", "__csrf"):
        if key in jar:
            ordered.append(f"{key}={jar[key]}")
    for key, val in jar.items():
        if key not in ("MUSIC_U", "__csrf"):
            ordered.append(f"{key}={val}")
    return "; ".join(ordered)


def save_cookie_to_env(env_path: str, cookie_str: str, csrf: str = "") -> str:
    """Atomically update NETEASE_COOKIE (reconciling NETEASE_CSRF and dropping stale NETEASE_UID) in .env with 0600 permissions."""
    if (not isinstance(cookie_str, str) or not cookie_str or not cookie_str.isascii()
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in cookie_str)):
        raise ValueError("invalid cookie value")
    if (not isinstance(csrf, str) or not csrf.isascii()
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in csrf)):
        raise ValueError("invalid csrf value")
    env_path = os.path.abspath(env_path)
    if os.path.islink(env_path):
        env_path = os.path.realpath(env_path)
    parent = os.path.dirname(env_path)
    os.makedirs(parent, exist_ok=True)

    existing_lines: list[str] = []
    if os.path.isfile(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            raw_text = f.read()
        existing_lines = [line.rstrip("\r") for line in raw_text.split("\n")]
        if existing_lines and existing_lines[-1] == "":
            existing_lines.pop()

    new_lines: list[str] = []
    wrote_cookie = False
    wrote_csrf = False
    cookie_has_csrf = any(
        part.strip().partition("=")[0].strip() == "__csrf"
        and bool(part.strip().partition("=")[2].strip())
        for part in cookie_str.split(";")
    )

    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key = stripped.partition("=")[0].strip()
        if key == "NETEASE_COOKIE":
            if not wrote_cookie:
                new_lines.append(f"NETEASE_COOKIE={cookie_str}")
                wrote_cookie = True
            continue
        if key == "NETEASE_CSRF":
            # Drop stale NETEASE_CSRF when __csrf is already inside NETEASE_COOKIE,
            # or update it when a separate csrf value is supplied.
            if csrf and not cookie_has_csrf and not wrote_csrf:
                new_lines.append(f"NETEASE_CSRF={csrf}")
                wrote_csrf = True
            continue
        if key == "NETEASE_UID":
            # Drop stale NETEASE_UID so switching accounts never pins a previous user's UID;
            # server.get_uid() resolves and caches the active account's UID from the cookie.
            continue
        new_lines.append(line)

    if not wrote_cookie:
        new_lines.insert(0, f"NETEASE_COOKIE={cookie_str}")
    if csrf and not cookie_has_csrf and not wrote_csrf:
        new_lines.insert(1, f"NETEASE_CSRF={csrf}")

    content = "\n".join(new_lines) + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix=".env.tmp.", dir=parent)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, env_path)
        os.chmod(env_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return env_path


# --- NetEase QR login & cookie refresh API calls ---

def _weapi_anonymous(core, path: str, payload: dict):
    """Run an unauthenticated weapi call without leaking any currently logged-in cookie."""
    using_cookie = getattr(core, "using_cookie", None)
    if using_cookie is not None:
        with using_cookie(""):
            return core._weapi_request(path, payload)
    return core._weapi_request(path, payload)


def create_qr_session(core) -> dict:
    """Ask NetEase for a fresh QR login unikey and return {unikey, url, svg, terminal}."""
    data, _ = _weapi_anonymous(core, "/login/qrcode/unikey", {"type": 1})
    if not isinstance(data, dict) or data.get("code") != 200 or not data.get("unikey"):
        return {"error": "Failed to create QR login key", "detail": data}
    unikey = str(data["unikey"]).strip()
    if not unikey or len(unikey) > 128:
        return {"error": "NetEase returned an invalid QR login key"}
    url = f"https://music.163.com/login?codekey={urllib.parse.quote(unikey, safe='')}"
    try:
        matrix = encode_qr(url)
    except ValueError:
        return {"error": "QR login URL exceeded maximum QR payload size"}
    return {
        "unikey": unikey,
        "url": url,
        "svg": render_qr_svg(matrix),
        "terminal": render_qr_terminal(matrix),
    }


def poll_qr_session(core, unikey: str) -> dict:
    """Poll NetEase QR login status for one unikey."""
    data, set_cookies = _weapi_anonymous(
        core, "/login/qrcode/client/login", {"key": str(unikey), "type": 1}
    )
    if not isinstance(data, dict):
        return {"status": "error", "error": "Invalid response from NetEase"}
    code = data.get("code")
    if code == 800:
        return {"status": "expired", "code": 800, "message": "二维码已过期，请重新生成"}
    if code == 801:
        return {"status": "waiting", "code": 801, "message": "等待网易云音乐 App 扫码"}
    if code == 802:
        return {
            "status": "scanned",
            "code": 802,
            "message": "已扫码，请在手机上点击确认登录",
            "nickname": data.get("nickname") or "",
        }
    if code == 803:
        parsed = parse_set_cookies(set_cookies, str(data.get("cookie") or ""))
        if not parsed.get("MUSIC_U"):
            return {
                "status": "error",
                "code": 803,
                "error": "Login succeeded but MUSIC_U cookie was missing from response",
            }
        cookie_str = merge_cookie_jar("", parsed)
        return {
            "status": "authorized",
            "code": 803,
            "cookie": cookie_str,
            "csrf": parsed.get("__csrf", ""),
            "cookie_keys": sorted(parsed.keys()),
        }
    return {
        "status": "error",
        "code": code,
        "error": data.get("message") or data.get("error") or f"Unexpected status {code}",
    }


def refresh_netease_cookie(core, persist: bool = True, env_path: str | None = None) -> dict:
    """Call /weapi/login/token/refresh and hot-reload/persist refreshed cookies if returned."""
    cookie_snapshot = getattr(core, "_cookie_state", None)
    if cookie_snapshot:
        original_cookie, original_csrf, generation = cookie_snapshot()
    else:
        original_cookie, original_csrf, generation = core.NETEASE_COOKIE, core.NETEASE_CSRF, None
    if not original_cookie:
        return {"ok": False, "error": "NETEASE_COOKIE is not configured"}
    data, set_cookies = core._weapi_request("/login/token/refresh", {})
    if not isinstance(data, dict) or data.get("code") != 200:
        return {"ok": False, "error": "Cookie refresh failed", "detail": data}
    updates = parse_set_cookies(set_cookies, str(data.get("cookie") or ""))
    if not updates:
        return {"ok": True, "updated": False, "message": "Session valid; NetEase did not rotate cookies"}
    merged = merge_cookie_jar(original_cookie, updates)
    next_csrf = updates.get("__csrf") or original_csrf
    try:
        core.apply_netease_cookie(merged, csrf=next_csrf, persist=persist,
                                  env_path=env_path, expected_generation=generation)
    except RuntimeError:
        return {"ok": False, "error": "Cookie changed during refresh; retry with the current session"}
    return {
        "ok": True,
        "updated": True,
        "cookie_keys": sorted(updates.keys()),
        "has_csrf": "__csrf" in updates or bool(core.get_csrf()),
    }


# --- Protected Web Admin Login Manager (/login) ---

class WebLoginManager:
    """Password-protected short-lived admin session + QR flow for /login."""

    _context = b"netease-music-studio/admin-login/v1"
    _SESSION_TTL = 10 * 60
    _QR_TTL = 5 * 60
    _LOGIN_WINDOW = 15 * 60
    _MAX_FAILED_IPS = 4_096
    _MAX_ACTIVE_SESSIONS = 256
    COOKIE_NAME = "nms_login_session"

    def __init__(self, *, signing_key: bytes, oauth_provider=None, static_token: str = "",
                 secure_cookie: bool = False, now=time.time) -> None:
        self._secret = bytes(signing_key)
        self._oauth = oauth_provider
        self._static_token = static_token
        self._secure_cookie = secure_cookie
        self._now = now
        self._lock = threading.Lock()
        self._failed_logins: dict[str, list[int]] = {}
        self._global_failures: list[int] = []
        self._next_login_attempt = 0
        self._qr_sessions: dict[str, dict] = {}
        self._active_sessions: dict[str, int] = {}
        self._revoked_sessions: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._oauth or self._static_token)

    @property
    def credential_label(self) -> str:
        return "部署密码（MCP_OAUTH_PASSWORD）" if self._oauth else "访问令牌（MCP_AUTH_TOKEN）"

    def check_password(self, address: str, password: object) -> None:
        """Verify admin credential using OAuth's atomic limiter (or an identical fallback)."""
        if not self.enabled:
            raise OAuthError("access_denied", "未配置部署密码或访问令牌，网页扫码登录已禁用", 403)
        if self._oauth is not None:
            self._oauth._check_password(address, password)
            return
        addr_key = normalize_rate_limit_key(address)
        with self._lock:
            now = int(self._now())
            cutoff = now - self._LOGIN_WINDOW
            self._global_failures = [s for s in self._global_failures if s > cutoff]
            for key, stamps in list(self._failed_logins.items()):
                recent = [s for s in stamps if s > cutoff]
                if recent:
                    self._failed_logins[key] = recent
                else:
                    del self._failed_logins[key]
            if len(self._failed_logins.get(addr_key, ())) >= 5:
                raise OAuthError("temporarily_unavailable", "该地址尝试过多，请稍后再试", 429)
            if len(self._global_failures) >= 50 and now < self._next_login_attempt:
                raise OAuthError("temporarily_unavailable", "登录请求过多，请稍后再试", 429)
            self._next_login_attempt = now + 60
            if hmac.compare_digest(str(password).encode(), self._static_token.encode()):
                self._failed_logins.pop(addr_key, None)
                return
            if addr_key not in self._failed_logins and len(self._failed_logins) >= self._MAX_FAILED_IPS:
                _evict_failed_login_slot(self._failed_logins, self._MAX_FAILED_IPS)
            self._failed_logins.setdefault(addr_key, []).append(now)
            self._global_failures.append(now)
            raise OAuthError("access_denied", "凭据错误", 200, show_form=True)

    def issue_session(self) -> tuple[str, dict]:
        now = int(self._now())
        exp = now + self._SESSION_TTL
        jti = secrets.token_urlsafe(16)
        claims = {
            "typ": "admin_login",
            "jti": jti,
            "csrf": secrets.token_urlsafe(24),
            "iat": now,
            "exp": exp,
        }
        with self._lock:
            for old_jti, old_exp in list(self._active_sessions.items()):
                if old_exp <= now:
                    self._active_sessions.pop(old_jti, None)
            if len(self._active_sessions) >= self._MAX_ACTIVE_SESSIONS:
                self._active_sessions.pop(next(iter(self._active_sessions)))
            self._active_sessions[jti] = exp
        return _sign(self._secret, self._context, claims), claims

    def verify_session(self, cookie_header: str | None) -> dict | None:
        if not self.enabled or not cookie_header:
            return None
        token = None
        for part in cookie_header.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k.strip() == self.COOKIE_NAME:
                token = v.strip()
                break
        if not token:
            return None
        claims = _verify(self._secret, self._context, token, "admin_login", self._now())
        if claims is None or not claims.get("jti") or not claims.get("csrf"):
            return None
        now = int(self._now())
        with self._lock:
            for jti, exp in list(self._revoked_sessions.items()):
                if exp <= now:
                    self._revoked_sessions.pop(jti, None)
            for jti, exp in list(self._active_sessions.items()):
                if exp <= now:
                    self._active_sessions.pop(jti, None)
            if claims["jti"] in self._revoked_sessions or claims["jti"] not in self._active_sessions:
                return None
        return claims

    def revoke_session(self, session: dict | None) -> None:
        """Revoke a signed admin session so a copied cookie cannot be reused."""
        if not isinstance(session, dict):
            return
        jti = session.get("jti")
        if not isinstance(jti, str) or not jti:
            return
        now = int(self._now())
        try:
            exp = int(session.get("exp") or 0)
        except (TypeError, ValueError):
            exp = 0
        with self._lock:
            self._active_sessions.pop(jti, None)
            for old_jti, old_exp in list(self._revoked_sessions.items()):
                if old_exp <= now:
                    self._revoked_sessions.pop(old_jti, None)
            if exp > now:
                self._revoked_sessions[jti] = exp
            if len(self._revoked_sessions) > 1024:
                self._revoked_sessions.pop(next(iter(self._revoked_sessions)))

    def verify_csrf(self, session: dict, supplied: object) -> bool:
        expected = str(session.get("csrf") or "")
        if not expected or not isinstance(supplied, str) or not supplied:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("ascii"))

    def set_cookie_header(self, token: str, clear: bool = False, secure: bool | None = None) -> str:
        attrs = [
            f"{self.COOKIE_NAME}={'' if clear else token}",
            "Path=/login",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={0 if clear else self._SESSION_TTL}",
        ]
        if self._secure_cookie if secure is None else bool(secure):
            attrs.append("Secure")
        return "; ".join(attrs)

    def register_qr(self, session_jti: str, unikey: str) -> str:
        now = int(self._now())
        qr_id = secrets.token_urlsafe(16)
        with self._lock:
            for key, item in list(self._qr_sessions.items()):
                if item["exp"] <= now:
                    self._qr_sessions.pop(key, None)
            if len(self._qr_sessions) >= 16:
                self._qr_sessions.pop(next(iter(self._qr_sessions)))
            self._qr_sessions[qr_id] = {
                "unikey": unikey,
                "owner": session_jti,
                "exp": now + self._QR_TTL,
            }
        return qr_id

    def lookup_qr(self, session_jti: str, qr_id: object) -> str | None:
        if not isinstance(qr_id, str) or not qr_id:
            return None
        now = int(self._now())
        with self._lock:
            item = self._qr_sessions.get(qr_id)
            if not item:
                return None
            if item["exp"] <= now:
                self._qr_sessions.pop(qr_id, None)
                return None
            if item["owner"] != session_jti:
                return None
            return item["unikey"]

    def drop_qr(self, qr_id: object) -> None:
        if isinstance(qr_id, str):
            with self._lock:
                self._qr_sessions.pop(qr_id, None)

    def password_page(self, error: str = "") -> str:
        err_html = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        return (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>网易云扫码登录 · NetEase Music Studio</title><style>"
            ":root{color-scheme:light dark}body{font:16px/1.6 system-ui,-apple-system,"
            "'Segoe UI',sans-serif;max-width:30rem;margin:10vh auto;padding:1.5rem;color:#1f2328}"
            "h1{font-size:1.45rem;margin:0 0 .5rem}p{margin:.75rem 0}"
            "form{display:grid;gap:1rem;margin-top:1.25rem}input,button{font:inherit;padding:.75rem}"
            "button{cursor:pointer;border:1px solid #1f6feb;background:#1f6feb;color:#fff;"
            "border-radius:.5rem}input[type=password]{border:1px solid #8c959f;border-radius:.5rem}"
            ".error{color:#b3261e}body{background:#fff}@media(prefers-color-scheme:dark){"
            "body{background:#0d1117;color:#e6edf3}input[type=password]{background:#161b22;"
            "color:#e6edf3;border-color:#30363d}button{background:#238636;border-color:#238636}}"
            "</style></head><body><h1>网易云账号登录管理</h1>"
            "<p>此页面用于扫码更新服务器内的网易云 Cookie。请先输入"
            + html.escape(self.credential_label) + "以确认你是部署者。</p>"
            + err_html
            + '<form method="post" action="/login">'
            + '<label>验证凭据 <input type="password" name="password" required '
              'autocomplete="current-password" autofocus></label>'
            + '<button type="submit">进入扫码页</button></form>'
            + '<p style="font-size:.8rem;opacity:.7">验证会话 10 分钟后自动过期；Cookie 仅保存在服务器本地 .env，不会下发给浏览器。</p>'
            + "</body></html>"
        )

    def dashboard_page(self, account: dict, csrf_token: str, nonce: str) -> str:
        logged_in = bool(account.get("logged_in"))
        nick = html.escape(str(account.get("nickname") or "未登录"))
        csrf_flag = "已包含" if account.get("has_csrf") else "缺失（写歌单可能 403）"
        status_text = f"已登录：{nick}（__csrf：{csrf_flag}）" if logged_in else "当前未登录或 Cookie 已过期"
        safe_csrf = html.escape(csrf_token)
        safe_nonce = html.escape(nonce)
        return (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>网易云扫码登录 · NetEase Music Studio</title><style>"
            ":root{color-scheme:light dark}body{font:16px/1.6 system-ui,-apple-system,"
            "'Segoe UI',sans-serif;max-width:34rem;margin:6vh auto;padding:1.5rem;color:#1f2328;background:#fff}"
            "h1{font-size:1.45rem;margin:0 0 .5rem}.card{border:1px solid #d0d7de;border-radius:.75rem;"
            "padding:1.25rem;margin:1rem 0}.actions{display:flex;flex-wrap:wrap;gap:.75rem;margin-top:1rem}"
            "button{font:inherit;padding:.65rem 1rem;cursor:pointer;border:1px solid #1f6feb;"
            "background:#1f6feb;color:#fff;border-radius:.5rem}button.secondary{background:transparent;"
            "color:inherit;border-color:#8c959f}#qr-box{display:grid;place-items:center;min-height:220px;"
            "margin:1rem 0}#qr-box svg{max-width:260px;height:auto;border-radius:.5rem}"
            ".msg{font-weight:500}.ok{color:#1a7f37}.err{color:#b3261e}.muted{opacity:.75;font-size:.9rem}"
            "@media(prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}"
            ".card{border-color:#30363d}button{background:#238636;border-color:#238636}"
            ".ok{color:#3fb950}.err{color:#f85149}}"
            "</style></head><body><h1>网易云扫码登录</h1>"
            f'<div class="card"><div class="muted">当前账号状态</div><div id="acc-status" class="msg">{status_text}</div></div>'
            '<div class="card"><div id="qr-status" class="msg">点击下方按钮生成网易云音乐登录二维码</div>'
            '<div id="qr-box"></div>'
            '<div class="actions">'
            '<button id="btn-qr" type="button">生成扫码二维码</button>'
            '<button id="btn-refresh" type="button" class="secondary">刷新当前 Cookie</button>'
            '<form method="post" action="/login/logout" style="margin:0">'
            f'<input type="hidden" name="csrf" value="{safe_csrf}">'
            '<button type="submit" class="secondary">退出管理会话</button></form>'
            "</div></div>"
            '<p class="muted">使用手机「网易云音乐」App 扫一扫确认登录。成功后将自动热更新内存并写入服务器 .env（含完整 MUSIC_U 与 __csrf），无需重启服务。</p>'
            f'<script nonce="{safe_nonce}">'
            f'const CSRF="{safe_csrf}";let timer=null,qrId=null;'
            'const qrBox=document.getElementById("qr-box"),qrStatus=document.getElementById("qr-status"),'
            'accStatus=document.getElementById("acc-status");'
            'function setMsg(el,text,cls){el.textContent=text;el.className="msg"+(cls?" "+cls:"");}'
            'function stopPoll(){if(timer){clearInterval(timer);timer=null;}}'
            'async function postJson(path,body){const r=await fetch(path,{method:"POST",'
            'headers:{"Content-Type":"application/json","X-CSRF-Token":CSRF},body:JSON.stringify(body||{})});'
            'const d=await r.json().catch(()=>({error:"请求失败"}));if(!r.ok)throw new Error(d.error||("HTTP "+r.status));return d;}'
            'async function startQr(){stopPoll();qrBox.innerHTML="";setMsg(qrStatus,"正在向网易云申请二维码…","");'
            'try{const d=await postJson("/login/qr",{});qrId=d.qr_id;qrBox.innerHTML=d.svg;'
            'setMsg(qrStatus,"请使用网易云音乐 App 扫描上方二维码","");'
            'timer=setInterval(pollQr,2000);}catch(e){setMsg(qrStatus,"生成失败："+e.message,"err");}}'
            'async function pollQr(){if(!qrId)return;try{const d=await postJson("/login/qr/poll",{qr_id:qrId});'
            'if(d.status==="waiting"){setMsg(qrStatus,"等待网易云音乐 App 扫码…","");}'
            'else if(d.status==="scanned"){setMsg(qrStatus,"已扫码"+(d.nickname?"（"+d.nickname+"）":"")+"，请在手机上点击确认登录","");}'
            'else if(d.status==="authorized"){stopPoll();qrId=null;qrBox.innerHTML="";'
            'const n=d.nickname||"已登录";const cf=d.has_csrf?"已包含":"缺失";'
            'setMsg(qrStatus,"登录成功！Cookie 已热更新并保存到 .env。","ok");'
            'setMsg(accStatus,"已登录："+n+"（__csrf："+cf+"）","ok");}'
            'else if(d.status==="expired"){stopPoll();qrId=null;setMsg(qrStatus,"二维码已过期，请点击重新生成","err");}'
            'else{stopPoll();setMsg(qrStatus,"状态异常："+(d.error||d.status),"err");}'
            '}catch(e){stopPoll();setMsg(qrStatus,"轮询失败："+e.message,"err");}}'
            'async function doRefresh(){setMsg(qrStatus,"正在向网易云刷新 Cookie…","");'
            'try{const d=await postJson("/login/refresh",{});'
            'if(d.ok){const m=d.updated?"Cookie 已刷新并写回 .env":"当前会话有效，网易云暂无需轮换";'
            'setMsg(qrStatus,m,"ok");if(d.nickname){setMsg(accStatus,"已登录："+d.nickname+"（__csrf："+(d.has_csrf?"已包含":"缺失")+"）","ok");}}'
            'else{setMsg(qrStatus,"刷新失败："+(d.error||"未知错误"),"err");}}'
            'catch(e){setMsg(qrStatus,"刷新失败："+e.message,"err");}}'
            'document.getElementById("btn-qr").addEventListener("click",startQr);'
            'document.getElementById("btn-refresh").addEventListener("click",doRefresh);'
            "</script></body></html>"
        )


# --- Interactive CLI runner (--qr-login / --refresh-cookie) ---

def run_cli_qr_login(core, env_path: str | None = None, timeout_seconds: int = 180) -> int:
    """Interactive terminal QR login: display QR, poll NetEase, save cookie to .env."""
    target_env = env_path or core.resolve_env_path()
    qr = create_qr_session(core)
    if qr.get("error"):
        print(f"创建登录二维码失败：{qr['error']}")
        return 1
    print("\n请使用手机「网易云音乐」App 扫描下方二维码登录：\n")
    print(qr["terminal"])
    print(f"\n二维码内容：{qr['url']}")
    print("等待扫码中（按 Ctrl+C 取消）...", flush=True)
    deadline = time.time() + timeout_seconds
    last_status = None
    try:
        while time.time() < deadline:
            time.sleep(2)
            res = poll_qr_session(core, qr["unikey"])
            status = res.get("status")
            if status != last_status:
                if status == "scanned":
                    who = f"（{res['nickname']}）" if res.get("nickname") else ""
                    print(f"已扫码{who}，请在手机上点击确认登录...", flush=True)
                last_status = status
            if status == "authorized":
                saved_path = core.apply_netease_cookie(
                    res["cookie"], csrf=res.get("csrf", ""), persist=True, env_path=target_env
                )
                acc = core.account_status({})
                keys = ", ".join(res.get("cookie_keys") or [])
                print(f"\n登录成功！已写入 {saved_path}（权限 0600，包含键：{keys}）")
                if acc.get("logged_in"):
                    print(f"账号：{acc.get('nickname')} (VIP={acc.get('vip_type')}, __csrf={acc.get('has_csrf')})")
                return 0
            if status == "expired":
                print("二维码已过期，请重新运行 --qr-login。")
                return 1
            if status == "error":
                print(f"扫码登录出错：{res.get('error')}")
                return 1
    except KeyboardInterrupt:
        print("\n已取消扫码登录。")
        return 130
    print("\n等待超时，请重新运行 --qr-login。")
    return 1


def run_cli_refresh_cookie(core, env_path: str | None = None) -> int:
    """CLI one-shot cookie refresh via /weapi/login/token/refresh."""
    target_env = env_path or core.resolve_env_path()
    res = refresh_netease_cookie(core, persist=True, env_path=target_env)
    if not res.get("ok"):
        print(f"刷新失败：{res.get('error')}")
        return 1
    acc = core.account_status({})
    if res.get("updated"):
        keys = ", ".join(res.get("cookie_keys") or [])
        print(f"刷新成功，已更新 {target_env}（轮换键：{keys}）")
    else:
        print(res.get("message", "当前会话有效"))
    if acc.get("logged_in"):
        print(f"账号：{acc.get('nickname')} (VIP={acc.get('vip_type')}, __csrf={acc.get('has_csrf')})")
    return 0
