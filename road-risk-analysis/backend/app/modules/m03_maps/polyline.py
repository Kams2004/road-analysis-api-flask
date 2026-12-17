"""Encoded polylines (precision 5: latitude, longitude), as Google and OSRM write them."""


def decode_polyline(text: str) -> list[tuple[float, float]]:
    """Encoded polyline (precision 5) → [(lat, lon)]; ValueError when it is not one."""
    out, i, lat, lon = [], 0, 0, 0
    while i < len(text):
        step = []
        for _ in range(2):
            shift = value = 0
            while True:
                if i >= len(text):
                    raise ValueError("cut short")
                b = ord(text[i]) - 63
                i += 1
                if not 0 <= b <= 63 or shift > 30:
                    raise ValueError("not a polyline")
                value |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            step.append(~(value >> 1) if value & 1 else value >> 1)
        lat, lon = lat + step[0], lon + step[1]
        if not (-9_000_000 <= lat <= 9_000_000 and -18_000_000 <= lon <= 18_000_000):
            raise ValueError("outside the world")
        out.append((lat / 1e5, lon / 1e5))
    return out
