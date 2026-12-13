"""Station argument normalization for shuttle skills. Uses built-ins only."""


def _listify(value):
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return list(value or [])
