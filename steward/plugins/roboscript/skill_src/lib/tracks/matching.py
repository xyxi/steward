"""Label aliases, category scores, and track footprint lookup. Uses built-ins only.

Requires _words for _alias and _p and _alias for _score and _is.
"""


def _words(name):
    return set(str(name or "").lower().replace("_", " ").replace("-", " ").split())


def _alias(label, cat):
    """``label`` names ``cat`` when one phrase contains the other, as perception may wrap a category in extra words."""
    if not label or not cat or label == cat:
        return False
    a, b = _words(label), _words(cat)
    return bool(a) and bool(b) and (a <= b or b <= a)


def _p(o, cat):
    # phase0-misnamed: perception may wrap a category in extra words, so either phrase still matches when one contains the other.
    label = o.get("category")
    if label == cat or (label and _words(label) and _words(cat) and
                        (_words(label) <= _words(cat) or _words(cat) <= _words(label))):
        return 1.0
    cats = o.get("categories") or {}
    return max([float(cats.get(cat, 0.0))] + [float(v) for k, v in cats.items()
                                              if _words(k) and (_words(k) <= _words(cat) or _words(cat) <= _words(k))])


def _score(o, cat):
    p = float((o.get("categories") or {}).get(cat, 0.0))
    if o.get("role") == cat:
        p += 1.0
    if o.get("category") == cat:
        p += 0.5
    elif _alias(o.get("category"), cat) or _alias(o.get("role"), cat):
        p += 0.4
    return p


def _is(o, cat):
    if o.get("category") == cat or _alias(o.get("category"), cat):
        return True
    return float((o.get("categories") or {}).get(cat, 0.0)) >= 0.5


def _footprint(o):
    size = o.get("extentM") or o.get("sizeM") or [0.0, 0.0]
    return float(max(size[:2])) if size else 0.0
