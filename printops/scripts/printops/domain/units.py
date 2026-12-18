# PrintOps v1.6.0 snapshot (upstream 11122313211/PrintOps@530c67f-dirty, synced 2026-12-18).
"""Deterministic physical units. No model or supplier assumptions are used."""
from decimal import Decimal
import re
import unicodedata

# ISO 216 + Chinese standard open sizes (大16开/正16开/大32开/正32开).
STANDARD_SIZES = {
    "A0": (841, 1189), "A1": (594, 841), "A2": (420, 594), "A3": (297, 420),
    "A4": (210, 297), "A5": (148, 210), "A6": (105, 148),
    "B0": (1000, 1414), "B1": (707, 1000), "B2": (500, 707),
    "B3": (353, 500), "B4": (250, 353), "B5": (176, 250), "B6": (125, 176),
    "大16开": (210, 285), "正16开": (185, 260),
    "大32开": (140, 203), "正32开": (130, 184),
}
FACTORS = {
    "mm": Decimal(1),
    "cm": Decimal(10),
    "m": Decimal(1000),
    "in": Decimal("25.4"),
    "inch": Decimal("25.4"),
}


def decimal_text(value):
    return format(Decimal(str(value)).normalize(), "f")


def dimension_values(value):
    """Return mm Decimals, or None for an ambiguous/invalid measurement.

    A trailing unit applies to preceding unitless axes only when no conflicting
    explicit unit appeared earlier. Mixed explicit units are converted
    separately; a missing unit is never silently assumed.
    """
    if not isinstance(value, str) or len(value) > 256:
        return None
    text = unicodedata.normalize("NFKC", value).strip()
    compact_std = re.sub(r"\s+", "", text)
    if compact_std in STANDARD_SIZES:
        return tuple(Decimal(v) for v in STANDARD_SIZES[compact_std])
    text = text.lower()
    text = text.replace("毫米", "mm").replace("厘米", "cm").replace("英寸", "in").replace('"', "in")
    text = re.sub(r"(?<![a-z])米", "m", text)
    text = re.sub(r"([ab])\s*-?\s*(\d)", r"\1\2", text)
    if text.upper() in STANDARD_SIZES:
        return tuple(Decimal(v) for v in STANDARD_SIZES[text.upper()])
    axes = re.split(r"\s*(?:[x×✕✖*]|\\\*)\s*", text)
    if len(axes) not in (2, 3):
        return None
    parsed = [re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(mm|cm|m|in|inch)?\s*", axis) for axis in axes]
    if not all(parsed):
        return None
    units = [match.group(2) for match in parsed]
    trailing = units[-1]
    if any(u is None for u in units):
        if not trailing:
            return None
        # Reject ambiguous mixed explicit + implicit units like "10cm × 20 × 30mm"
        explicit_units = {u for u in units if u is not None}
        if len(explicit_units) > 1:
            return None
    values = tuple(Decimal(match.group(1)) * FACTORS[match.group(2) or trailing] for match in parsed)
    return values if all(Decimal(0) < v <= Decimal(1000000) for v in values) else None


def normalize_dimension(value):
    values = dimension_values(value)
    if values is not None:
        return "×".join(decimal_text(v) for v in values) + " mm"
    return str(value or "").strip()


def normalize_length(value):
    """Normalize scalar dimensions such as bleed and material thickness."""
    if not isinstance(value, str):
        return value
    pattern = r"(\d+(?:\.\d+)?)\s*(mm|毫米|cm|厘米|inch|in|英寸)(?![a-z])"

    def convert(match):
        unit = {"毫米": "mm", "厘米": "cm", "英寸": "in"}.get(match[2].lower(), match[2].lower())
        return decimal_text(Decimal(match[1]) * FACTORS[unit]) + " mm"

    return re.sub(pattern, convert, value, flags=re.I)
