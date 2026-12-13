"""Planar distances, positions, angles, and support frame transforms. Uses math."""


def _d(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _wrap(a):
    return math.atan2(math.sin(a), math.cos(a))


def _xy(o):
    return o["position"][:2]


def _inside(obj, sup, margin=0.05):
    size = sup.get("sizeM") or sup.get("extentM")
    if not size or obj.get("position") is None or sup.get("position") is None:
        return False
    yaw = math.radians(sup.get("yawDeg") or 0.0)
    dx = obj["position"][0] - sup["position"][0]
    dy = obj["position"][1] - sup["position"][1]
    lx = math.cos(yaw) * dx + math.sin(yaw) * dy
    ly = -math.sin(yaw) * dx + math.cos(yaw) * dy
    above = obj["position"][2] >= sup["position"][2] - 0.02
    return abs(lx) <= size[0] / 2 + margin and abs(ly) <= size[1] / 2 + margin and above


def to_local(sup, xy):
    yaw = math.radians(sup.get("yawDeg") or 0.0)
    dx, dy = xy[0] - sup["position"][0], xy[1] - sup["position"][1]
    c, s = math.cos(yaw), math.sin(yaw)
    return c * dx + s * dy, -s * dx + c * dy


def to_world(sup, lx, ly):
    yaw = math.radians(sup.get("yawDeg") or 0.0)
    c, s = math.cos(yaw), math.sin(yaw)
    return [sup["position"][0] + c * lx - s * ly, sup["position"][1] + s * lx + c * ly]
