"""Grasp a bound track. Requires math and SkillError. Put-back uses the reach release."""


def transport_pick_brief(receipt):
    return (f"feasible={receipt.get('feasible')} risk={receipt.get('risk')} within={receipt.get('withinRiskLimit')} "
            f"issues={[str(item)[:160] for item in (receipt.get('issues') or [])[:3]]}")


async def transport_put_back(ego, support, at):
    """Release the held track onto a support. True when the hand is empty afterwards."""
    if support is None:
        return False
    summary = await ego.summary()
    result = await transport_place_reach(
        ego, summary, support, at=at, avoid=(), keep_away=0.1, keep_out=(),
    )
    return result.get("status") == "complete"


async def transport_pick_direct(ego, summary, obj, attempts=3, support=None, home=None):
    """Grasp one bound track. An acceptable prediction is run for 1200 s, with up to 3 polls."""
    held = transport_held(summary)
    if held == obj["id"]:
        return make_result(
            "complete", "The hand already holds the selected track.",
            held_after=held, facts=[make_fact(
                "The selected track is already held.", "observed",
                {"method": "ego.summary", "id": obj["id"], "t": summary.get("t")},
            )],
        )
    if held not in (None, "unknown"):
        await transport_put_back(ego, support, home)
        summary = await ego.summary()
        return make_result(
            "blocked", "The hand held a different track, so it was put back.",
            held_after=transport_held(summary),
            remaining=["clear the hand and grasp the selected track"],
        )
    last = None
    for attempt in range(max(1, int(attempts))):
        receipt = await ego.predict("pick", target=obj["id"])
        if not receipt.get("withinRiskLimit"):
            ego.log(f"pick {obj['id']} try {attempt}: {transport_pick_brief(receipt)}")
            last = receipt
            fresh = await ego.summary()
            await transport_view_clearance(ego, fresh, obj, 0.85, looks=2)
            fresh = await ego.summary()
            obj = next((row for row in fresh["objects"] if row["id"] == obj["id"]), None)
            if obj is None:
                return make_result(
                    "unknown", "The selected track was not seen after looking.",
                    remaining=["locate the selected track"], held_after=transport_held(fresh),
                )
            receipt = await ego.predict("pick", target=obj["id"])
            if not receipt.get("withinRiskLimit"):
                ego.log(f"pick {obj['id']} after look: {transport_pick_brief(receipt)}")
                last = receipt
                continue
        try:
            job = await transport_finish(ego, receipt, 1200.0, 3, 1200.0)
        except SkillError as exc:
            ego.log(f"pick {obj['id']}: receipt refused: {str(exc)[:120]}")
            continue
        summary = await ego.summary()
        held = transport_held(summary)
        ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:140]} holding={held}")
        if held == obj["id"]:
            return make_result(
                "complete", "The selected track is held.",
                held_after=held, facts=[make_fact(
                    "The grasp closed on the selected track.", "observed",
                    {"method": "ego.summary", "id": held, "t": summary.get("t")},
                )],
            )
        if held not in (None, "unknown"):
            back = home
            if back is None and obj.get("position"):
                back = [float(obj["position"][0]), float(obj["position"][1])]
            await transport_put_back(ego, support, back)
            summary = await ego.summary()
            return make_result(
                "blocked", "The hand closed on a different track, so it was put back.",
                held_after=transport_held(summary),
                remaining=["grasp the selected track"],
            )
        summary = await ego.summary()
        obj = next((row for row in summary["objects"] if row["id"] == obj["id"]), None)
        if obj is None:
            return make_result(
                "unknown", "The selected track was not seen after a failed grasp.",
                remaining=["locate the selected track"], held_after=transport_held(summary),
            )
    summary = await ego.summary()
    return make_result(
        "blocked", f"The grasp was not accepted: {transport_pick_brief(last or {})}",
        held_after=transport_held(summary), remaining=["grasp the selected track"],
    )


async def transport_pick_tracked(ego, obj, hint, attempt, exclude=()):
    """Grasp used by a transfer. A fresh first try does not look. The run waits 600 s."""
    stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
    if attempt > 1 or stale:
        summary = await ego.summary()
        await transport_view_approach(ego, summary, obj, 0.9, None if attempt < 3 else 1.0)
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
    receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    tries = 0
    emptied = False
    while not receipt.get("withinRiskLimit") and tries < 3:
        inner = transport_held_contents(receipt, obj["id"])
        if inner and not emptied and obj.get("on"):
            emptied = True
            for cid in inner:
                ego.log(f"pick {obj['id']}: it holds {cid}; taking that out first")
                try:
                    await transport_fit_given(ego, {
                        "object": {"id": cid}, "destination": {"id": obj["on"]}, "attempts": 2, "fit": "given",
                    })
                except SkillError as exc:
                    ego.log(f"taking {cid} out of {obj['id']}: {str(exc)[:120]}")
            summary = await ego.summary()
            obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
            receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
            continue
        tries += 1
        ego.log(f"pick {obj['id']}: {transport_short(receipt)}; looking closer")
        summary = await ego.summary()
        await transport_view_approach(
            ego, summary, obj, 0.9 if tries < 3 else 0.75, [None, 0.8, -0.8][tries - 1],
        )
        summary = await ego.summary()
        obj = transport_rematch(summary["objects"], obj["id"], hint, exclude=exclude) or obj
        receipt, obj = await transport_predict_pick(ego, obj, hint, exclude)
    if not receipt.get("withinRiskLimit"):
        return None, obj, transport_short(receipt)
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        return None, obj, f"receipt refused: {str(exc)[:120]}"
    summary = await ego.summary()
    held = transport_held(summary)
    ego.log(f"pick {obj['id']}: {job.get('state')} {str(job.get('message'))[:120]} holding={held}")
    return held, obj, f"{job.get('state')}: {str(job.get('message'))[:120]}"
