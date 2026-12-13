"""Board fastening prediction receipts. Uses built-ins only."""


def _brief(r):
    return (f"feasible={r.get('feasible')} risk={r.get('risk')} within={r.get('withinRiskLimit')} "
            f"issues={[str(i)[:200] for i in (r.get('issues') or [])[:3]]}")
