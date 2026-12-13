"""Short prediction receipts for grasp and placement. Uses built-ins only."""


def _brief(r):
    return (f"feasible={r.get('feasible')} risk={r.get('risk')} within={r.get('withinRiskLimit')} "
            f"issues={[str(i)[:160] for i in (r.get('issues') or [])[:3]]}")


def short(receipt):
    return (f"feasible={receipt.get('feasible')} risk={float(receipt.get('risk') or 0.0):.2f} "
            f"issues={[str(i)[:100] for i in (receipt.get('issues') or [])[:2]]}")
