"""Footprint measurements and category lookup for tableware. Uses _alias for category lookup."""


def footprint(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(max(size[0], size[1])) if size else 0.0


def area(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(size[0]) * float(size[1])


def kind(o, cats):
    for key in ("role", "category"):
        if o.get(key) in cats:
            return o.get(key)
    for key in ("role", "category"):
        alias = next((c for c in cats if _alias(o.get(key), c)), None)
        if alias:
            return alias
    probs = o.get("categories") or {}
    best = max(cats, key=lambda c: float(probs.get(c, 0.0)))
    return best if float(probs.get(best, 0.0)) >= 0.35 else None
