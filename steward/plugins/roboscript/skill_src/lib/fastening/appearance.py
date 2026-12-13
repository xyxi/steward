"""Declared colour swatches and an edge-posture measurement.

Channel tests, the exclusion band, and the minimum cell count come from the caller.
"""


def _colour_matches(colour, swatch):
    """True when one reported colour passes every test on one declared swatch."""
    if not isinstance(colour, (list, tuple)) or len(colour) < 3 or not isinstance(swatch, dict):
        return False
    channels = []
    for value in list(colour)[:3]:
        try:
            channels.append(float(value))
        except (TypeError, ValueError):
            return False
    tests = swatch.get("tests") or []
    if not isinstance(tests, list) or not tests:
        return False
    peak = max(channels)
    floor = swatch.get("floor")
    if floor is not None:
        try:
            peak = max(peak, float(floor))
        except (TypeError, ValueError):
            return False
    for test in tests:
        if not isinstance(test, dict):
            return False
        index = test.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(channels):
            return False
        left = channels[index]
        against = test.get("against")
        if against == "peak":
            right = peak
        elif against == "channel":
            other = test.get("other")
            if isinstance(other, bool) or not isinstance(other, int) or other < 0 or other >= len(channels):
                return False
            right = channels[other]
        elif against == "min":
            first = test.get("a")
            second = test.get("b")
            if isinstance(first, bool) or not isinstance(first, int) or first < 0 or first >= len(channels):
                return False
            if isinstance(second, bool) or not isinstance(second, int) or second < 0 or second >= len(channels):
                return False
            right = min(channels[first], channels[second])
        else:
            return False
        try:
            scale = float(test.get("scale"))
        except (TypeError, ValueError):
            return False
        threshold = scale * right
        op = test.get("op")
        if op == "gt":
            passed = left > threshold
        elif op == "lt":
            passed = left < threshold
        elif op == "ge":
            passed = left >= threshold
        elif op == "le":
            passed = left <= threshold
        else:
            return False
        if not passed:
            return False
    return True


def _matching_swatch(colour, swatches):
    """Name of the first declared swatch the colour passes, or an empty string."""
    if not isinstance(swatches, list):
        return ""
    for swatch in swatches:
        if isinstance(swatch, dict) and _colour_matches(colour, swatch):
            name = swatch.get("name")
            if isinstance(name, str) and name:
                return name
    return ""


def _swatch_named(swatches, name):
    """The declared swatch with this name, or None when the document has none."""
    if not name or not isinstance(swatches, list):
        return None
    for swatch in swatches:
        if isinstance(swatch, dict) and swatch.get("name") == name:
            return swatch
    return None


def _edge_level_measured(result):
    """True when an edge posture is level and the hole-to-body gap is inside the stay band."""
    if not isinstance(result, dict) or result.get("level") is not True:
        return False
    gap = result.get("holesToBodyM")
    if isinstance(gap, bool) or not isinstance(gap, (int, float)):
        return False
    return gap <= 0.03
