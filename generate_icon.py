"""
generate_icon.py
----------------
Generates ecowatch_icon.ico using only Python stdlib (struct + zlib).
Draws a dark rounded square with a green lightning bolt / leaf shape.

Run before building:
    python generate_icon.py
"""

import struct
import zlib
import os

def make_png(size, bg_rgb, fg_rgb):
    """
    Minimal PNG generator — no PIL required.
    Draws a dark background with a stylised 'E' leaf / bolt shape.
    """
    w = h = size
    pixels = []

    cx, cy = w // 2, h // 2
    r_outer = int(w * 0.45)

    def in_bolt(x, y):
        """Simple lightning-bolt / leaf polygon, centred."""
        nx = (x - cx) / r_outer
        ny = (y - cy) / r_outer
        # Upper-right triangle
        if ny < 0 and nx > -0.55 and nx < 0.55 and (nx + ny) > -0.5 and ny < -0.05:
            return True
        # Lower-left triangle
        if ny > 0 and nx > -0.55 and nx < 0.55 and (nx + ny) < 0.5 and ny > 0.05:
            return True
        # Centre bridge
        if abs(ny) < 0.12 and abs(nx) < 0.3:
            return True
        return False

    for y in range(h):
        row = []
        for x in range(w):
            # rounded-square mask for background
            dx = abs(x - cx) - (w // 2 - w // 5)
            dy = abs(y - cy) - (h // 2 - h // 5)
            corner_r = w // 5
            in_bg = (max(0, dx)**2 + max(0, dy)**2) < corner_r**2 or \
                    (dx <= 0 or dy <= 0)

            if in_bg and in_bolt(x, y):
                row.extend(fg_rgb + [255])
            elif in_bg:
                row.extend(bg_rgb + [255])
            else:
                row.extend([0, 0, 0, 0])   # transparent
        pixels.append(bytes(row))

    def chunk(name, data):
        c = struct.pack('>I', len(data)) + name + data
        return c + struct.pack('>I', zlib.crc32(c[4:]) & 0xffffffff)

    raw = b''
    for row in pixels:
        raw += b'\x00' + row   # filter type 0

    ihdr = struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)
    png  = b'\x89PNG\r\n\x1a\n'
    png += chunk(b'IHDR', ihdr)
    png += chunk(b'IDAT', zlib.compress(raw, 9))
    png += chunk(b'IEND', b'')
    return png


def png_to_ico(png_data_list):
    """
    Wraps multiple PNG blobs into a .ico container.
    sizes must be in png_data_list as [(size, png_bytes), ...]
    """
    n = len(png_data_list)
    # ICO header: reserved(2) type(2) count(2)
    header = struct.pack('<HHH', 0, 1, n)

    offset = 6 + n * 16   # header + directory entries
    directory = b''
    images    = b''

    for size, png_bytes in png_data_list:
        sz = size if size < 256 else 0   # 0 means 256 in ICO format
        entry = struct.pack('<BBBBHHII',
                            sz, sz,       # width, height
                            0,            # colour count (0 = truecolour)
                            0,            # reserved
                            1,            # colour planes
                            32,           # bits per pixel
                            len(png_bytes),
                            offset)
        directory += entry
        images    += png_bytes
        offset    += len(png_bytes)

    return header + directory + images


if __name__ == "__main__":
    BG  = [0x0a, 0x0c, 0x12]   # widget dark background
    FG  = [0x4a, 0xde, 0x80]   # EcoWatch green

    sizes = [16, 32, 48, 64, 128, 256]
    png_list = [(s, make_png(s, BG, FG)) for s in sizes]
    ico = png_to_ico(png_list)

    out = os.path.join(os.path.dirname(__file__), "ecowatch_icon.ico")
    with open(out, "wb") as f:
        f.write(ico)
    print(f"Icon written: {out}  ({len(ico):,} bytes, sizes: {sizes})")
