"""Move selected tracks onto placements. Requires math and SkillError."""


def transport_label_rank(obj, hint):
    """2 when a caller label matches exactly, 1 when it is only likely, 1 when no label was given."""
    hint = hint or {}
    names = []
    if hint.get("category"):
        names.append(hint["category"])
    for alias in hint.get("aliases") or []:
        if alias not in names:
            names.append(alias)
    if not names:
        return 1
    likely = 0
    for name in names:
        if obj.get("role") == name or obj.get("category") == name:
            return 2
        if float((obj.get("categories") or {}).get(name, 0.0)) >= 0.25:
            likely = 1
    return likely


def transport_rematch(objects, want_id, hint, held=None, far=False, exclude=(), loose=False):
    """The track as the latest snapshot knows it: same id, else the caller hint nearby."""
    found = next((row for row in objects if row["id"] == want_id and row["id"] not in exclude), None)
    if found is not None:
        return found
    if not hint:
        return None
    pos = hint.get("position")
    footprint = float(hint.get("footprint") or 0.0)
    color = hint.get("color")
    big = footprint >= 0.5
    reach = 10.0 if far else (0.7 if big else 0.3)
    tolerance = max(0.04, 0.35 * footprint)
    found = []
    for row in objects:
        if row.get("existence", 1.0) < 0.5 or (held and row["id"] == held) or row["id"] in exclude:
            continue
        if pos is not None and row.get("position") is not None and math.dist(row["position"][:2], pos[:2]) > reach:
            continue
        rank = transport_label_rank(row, hint)
        spot = loose and pos is not None and rank > 0 and row.get("position") is not None \
            and math.dist(row["position"][:2], pos[:2]) <= 0.08
        have = transport_footprint(row)
        if footprint and abs(have - footprint) > tolerance and not (big and have >= 0.4) and not spot:
            continue
        same_place = pos is not None and footprint > 0 and row.get("position") is not None \
            and math.dist(row["position"][:2], pos[:2]) <= 0.12
        if rank == 0 and not big and not same_place:
            continue
        if rank == 0 and big and not {"support-surface", "receptacle"} & set(row.get("affordances") or []):
            continue
        if rank == 0 and far and pos is not None and row.get("position") is not None \
                and math.dist(row["position"][:2], pos[:2]) > 0.7:
            continue
        found.append(row)
    if not found:
        return None

    def sort_key(row):
        color_ok = 0 if (color and row.get("color") == color) else 1
        distance = math.dist(row["position"][:2], pos[:2]) if pos is not None and row.get("position") else 0.0
        return (-transport_label_rank(row, hint), color_ok, round(distance, 2), abs(transport_footprint(row) - footprint))

    return min(found, key=sort_key)


def transport_support_local(support, xy):
    yaw = math.radians(support.get("yawDeg") or 0.0)
    dx, dy = xy[0] - support["position"][0], xy[1] - support["position"][1]
    return [math.cos(yaw) * dx + math.sin(yaw) * dy, -math.sin(yaw) * dx + math.cos(yaw) * dy]


def transport_inside(obj, support, margin=0.05):
    size = support.get("extentM") or support.get("sizeM")
    if not size or obj.get("position") is None or support.get("position") is None:
        return False
    local = transport_local_offset(support, obj["position"], 4)
    return abs(local[0]) <= size[0] / 2 + margin and abs(local[1]) <= size[1] / 2 + margin


def transport_rests(obj, support, relation):
    if obj is None or support is None or obj.get("position") is None or support.get("position") is None:
        return False
    if obj.get("on") == support["id"]:
        return True
    if relation == "centred":
        return math.dist(obj["position"][:2], support["position"][:2]) <= max(0.05, 0.3 * transport_footprint(support)) \
            and obj["position"][2] >= support["position"][2] - 0.03
    if relation == "inside":
        return transport_inside(obj, support, 0.03)
    return transport_inside(obj, support, 0.03) and obj["position"][2] >= support["position"][2] - 0.05


def transport_held_contents(receipt, obj_id):
    """Ids a pick refusal says rest in the track."""
    for issue in receipt.get("issues") or []:
        text = str(issue)
        if "take those out first" in text and " holds " in text:
            part = text.split(" holds ", 1)[1].split(";", 1)[0]
            return [word.strip() for word in part.split(",") if word.strip().startswith("e:") and word.strip() != obj_id]
    return []


async def transport_predict_pick(ego, obj, hint, exclude=()):
    receipt = await ego.predict("pick", target=obj["id"])
    if not receipt.get("feasible") and any("unknown" in str(item) for item in receipt.get("issues") or []):
        fresh = transport_rematch((await ego.summary())["objects"], obj["id"], hint, exclude=exclude)
        if fresh is not None and fresh["id"] != obj["id"]:
            ego.log(f"pick: rematched {obj['id']} -> {fresh['id']}")
            obj = fresh
            receipt = await ego.predict("pick", target=obj["id"])
    return receipt, obj


def transport_squared(support, want):
    axis = math.radians(support.get("yawDeg") or 0.0)
    return sorted((transport_wrap(axis + k * math.pi / 2) for k in range(4)),
                  key=lambda angle: abs(transport_wrap(angle - want)))


async def transport_held_yaw(ego):
    summary = await ego.summary()
    held = transport_held(summary)
    obj = next((row for row in summary["objects"] if row["id"] == held), None)
    return math.radians(obj.get("yawDeg") or 0.0) if obj is not None else None


async def transport_retain(ego, obj, retain):
    """Apply a caller label when the snapshot names the track otherwise."""
    if obj is None or not retain or not retain.get("label"):
        return False
    label = retain["label"]
    affordances = retain.get("affordances")
    has = not affordances or set(affordances) <= set(obj.get("affordances") or [])
    if obj.get("category") == label and obj.get("role") == label and has:
        return False
    try:
        await ego.annotate(obj["id"], label=label, affordances=affordances)
        ego.log(f"retained {obj['id']} as {label}")
        return True
    except Exception as exc:  # noqa: BLE001 - an id that just vanished
        ego.log(f"annotate {obj['id']}: {str(exc)[:100]}")
        return False


async def transport_place_given(ego, support, on_hint, spot, offset, clearance, square=False, edge_keep=None,
                                hint=None, retain=None, retain_support=None, yaw=None, yaw_mode=None,
                                strict_offset=False):
    """Predict and run a place. A wrist-turn or edge-margin refusal retries squared orientations or shrinks inward."""
    receipt = None
    yaws = []
    if yaw is not None:
        if yaw_mode in ("centre", "offset"):
            target_world = math.radians(float(support.get("yawDeg") or 0.0)) + float(yaw)
        else:
            target_world = float(yaw)
        yaws = [target_world]
    elif square:
        base = await transport_held_yaw(ego)
        if base is not None:
            yaws = transport_squared(support, base)[:2]
    looks = 0
    tries = 0
    limit = 6
    predict_budget = {"used": 0, "limit": limit}
    half_tried = False
    pinned = False
    cur_offset = [float(offset[0]), float(offset[1])] if offset is not None else None
    offset_shrinks = 0
    nest_looks = ((None, None), (None, 0.8), (0.8, -0.8), (0.75, 1.3), (0.75, -1.3))
    while tries < limit and predict_budget["used"] < predict_budget["limit"]:
        tries += 1
        summary = await ego.summary()
        objects, held = summary["objects"], transport_held(summary)
        support = (transport_rematch(objects, support["id"], on_hint, held=held)
                   or transport_rematch(objects, support["id"], on_hint, held=held, far=True)
                   or transport_rematch(objects, support["id"], on_hint, held=held, loose=True) or support)
        if retain_support and transport_footprint(support) < 0.55:
            await transport_retain(ego, support, retain_support)
        held_row = next((row for row in objects if row.get("id") == held), None)
        close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
        if tries == 1:
            summary, support = await transport_refresh_support(
                ego, summary, support, close_rel=close_rel, strict_offset=strict_offset,
            )
            objects, held = summary["objects"], transport_held(summary)
            support = (transport_rematch(objects, support["id"], on_hint, held=held) or support)
            held_row = next((row for row in objects if row.get("id") == held), held_row)
        extra = {}
        if spot is not None:
            extra["offset"] = transport_local_offset(support, spot, 4)
        elif cur_offset is not None:
            extra["offset"] = [float(cur_offset[0]), float(cur_offset[1])]
        if clearance is not None:
            extra["clearance"] = float(clearance)
        if edge_keep is not None:
            extra["edgeKeep"] = max(0.03, float(edge_keep))
        if (tries == limit or predict_budget["used"] + 1 >= predict_budget["limit"]) and not strict_offset:
            extra.pop("offset", None)
        if yaws:
            extra["yaw"] = round(yaws.pop(0), 4)
        elif yaw is not None:
            if yaw_mode in ("centre", "offset"):
                extra["yaw"] = round(math.radians(float(support.get("yawDeg") or 0.0)) + float(yaw), 4)
            else:
                extra["yaw"] = round(float(yaw), 4)
        if close_rel:
            extra["closeRelease"] = True
        predict_budget["used"] += 1
        receipt = await ego.predict("place", on=support["id"], **extra)
        if receipt.get("withinRiskLimit"):
            cur_off = extra.get("offset")
            is_center_off = (
                cur_off is not None and len(cur_off) >= 2
                and math.hypot(float(cur_off[0]), float(cur_off[1])) <= 0.025
            )
            extra, receipt = await _place_optimize_gentle_reach(
                ego, support, extra, receipt, center_target=is_center_off,
                allow_180_flip=(yaw is None),
                predict_budget=predict_budget,
                held_obj=held_row,
            )
            if not receipt.get("withinRiskLimit"):
                continue
            try:
                job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
            except SkillError as exc:
                ego.log(f"place: receipt refused ({str(exc)[:100]})")
                continue
            ego.log(f"place on {support['id']} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
            return job, support, receipt
        ego.log(f"place on {support['id']} {extra}: {transport_short(receipt)}")
        issues = " ".join(str(item) for item in receipt.get("issues") or [])
        offset_edge_refused = ("requested offset is within" in issues or "of the edge" in issues) and "offset" in extra
        if offset_edge_refused:
            if (cur_offset is not None and not strict_offset
                    and math.hypot(cur_offset[0], cur_offset[1]) > 1e-4 and offset_shrinks < 4):
                parsed_keep = 0.0
                if "within " in issues:
                    try:
                        parsed_keep = float(issues.split("within ", 1)[1].split()[0])
                    except (ValueError, IndexError):
                        parsed_keep = 0.0
                held_fp = transport_footprint(held_row) if held_row else 0.0
                keep_m = max(held_fp / 2.0, parsed_keep) + 0.008
                sup_sz = support.get("extentM") or support.get("sizeM") or ()
                new_off = None
                if len(sup_sz) >= 2 and _finite_number(sup_sz[0]) and _finite_number(sup_sz[1]):
                    lim_x = max(0.0, float(sup_sz[0]) / 2.0 - keep_m)
                    lim_y = max(0.0, float(sup_sz[1]) / 2.0 - keep_m)
                    if lim_x > 1e-4 or lim_y > 1e-4:
                        clamped = [
                            round(max(-lim_x, min(lim_x, cur_offset[0])), 4),
                            round(max(-lim_y, min(lim_y, cur_offset[1])), 4),
                        ]
                        if math.hypot(clamped[0] - cur_offset[0], clamped[1] - cur_offset[1]) >= 0.008:
                            new_off = clamped
                if new_off is None:
                    norm = math.hypot(cur_offset[0], cur_offset[1])
                    if norm <= 0.025:
                        new_off = [0.0, 0.0]
                    else:
                        scale = max(0.0, norm - max(0.025, 0.30 * norm)) / norm
                        new_off = [round(cur_offset[0] * scale, 4), round(cur_offset[1] * scale, 4)]
                ego.log(f"place on {support['id']}: shrinking edge-rejected offset {cur_offset} -> {new_off}")
                cur_offset = new_off
                offset_shrinks += 1
                limit = min(9, max(limit, tries + 2))
                predict_budget["limit"] = max(predict_budget["limit"], limit)
                continue
            if strict_offset:
                if yaw is None and not half_tried:
                    half_tried = True
                    sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
                    yaws = [transport_wrap(sup_yaw + k * (math.pi / 2.0)) for k in range(4)]
                    continue
                if looks >= 1:
                    break
        if "from the edge" in issues and yaw is None and not half_tried:
            half_tried = True
            await transport_observe(ego)
            await transport_observe(ego)
            fresh_obs = await ego.summary()
            support = (transport_rematch(fresh_obs["objects"], support["id"], on_hint, held=transport_held(fresh_obs))
                       or support)
            sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
            yaws = [transport_wrap(sup_yaw + k * (math.pi / 2.0)) for k in range(4)]
            continue
        if "wrist turn" in issues and yaw is None and not yaws and not half_tried:
            half_tried = True
            base = await transport_held_yaw(ego)
            if base is not None:
                yaws = transport_squared(support, base + math.pi)[:3]
                continue
        if "no free spot" in issues and "offset" not in extra:
            break
        if "open it first" in issues:
            break
        if any(k in issues for k in ("does not nest", "too large to nest", "not a support", "neither a surface")) and not pinned:
            if "does not nest inside" in issues and retain:
                pinned = True
                summary = await ego.summary()
                held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
                if await transport_retain(ego, held_row, retain):
                    continue
            ssz = support.get("sizeM") or support.get("extentM") or ()
            orig_saff = list(support.get("affordances") or ())
            saff = set(orig_saff)
            if (not retain and len(ssz) >= 3 and float(ssz[2]) <= 0.075 and min(float(ssz[0]), float(ssz[1])) >= 0.20
                    and "pullable" not in saff and "pourable" not in saff
                    and ("receptacle" in saff or "support-surface" not in saff)):
                pinned = True
                new_saff = sorted((saff - {"receptacle", "container"}) | {"support-surface"})
                try:
                    await ego.annotate(support["id"], affordances=new_saff)
                    probe = await ego.predict("place", on=support["id"], **extra)
                    if probe.get("withinRiskLimit"):
                        try:
                            job = await transport_finish(ego, probe, 600.0, 6, 300.0)
                            if job.get("state") == "succeeded":
                                ego.log(f"place on {support['id']} {extra}: {job.get('state')} {str(job.get('message'))[:120]}")
                                return job, support, probe
                        except SkillError as exc:
                            ego.log(f"place: receipt refused ({str(exc)[:100]})")
                    await ego.annotate(support["id"], affordances=orig_saff)
                except Exception:  # noqa: BLE001
                    try:
                        await ego.annotate(support["id"], affordances=orig_saff)
                    except Exception:  # noqa: BLE001
                        pass
        if yaws:
            continue
        nest = "of clearance with" in issues or "too large to nest" in issues
        if nest:
            limit = 9
            predict_budget["limit"] = max(predict_budget["limit"], limit)
        if looks < (len(nest_looks) if nest else 2):
            dist, side = nest_looks[looks] if nest else (None, [None, 0.8][looks])
            summary = await ego.summary()
            await transport_view_approach(
                ego, summary, support, dist or (1.0 if transport_footprint(support) < 0.4 else 1.1), side,
            )
            if nest:
                await transport_sleep(ego, 1.5)
            looks += 1
        elif tries < limit - 1:
            tries = limit - 1
    return None, support, receipt


async def transport_verify(ego, held_id, hint, support, on_hint, where, relation, advisory=False,
                           exclude_ids=(), pre_scene_ids=None):
    obj = None
    excl_base = (set(exclude_ids or ()) - {held_id}) if held_id else set(exclude_ids or ())
    pre_all = ((set(pre_scene_ids) - {held_id}) if held_id else set(pre_scene_ids)) if pre_scene_ids is not None else set()
    for clear in (False, True):
        if clear:
            summary = await ego.summary()
            distance = 1.0 if transport_footprint(support) < 0.4 else 1.1
            await transport_view_approach(ego, summary, support, distance)
        else:
            await transport_sleep(ego, 1.0)
            if advisory:
                await transport_observe(ego)
            else:
                await ego.observe()
        summary = await ego.summary()
        objects = summary["objects"]
        if transport_held(summary) is not None:
            return False, None, support
        support = transport_rematch(objects, support["id"], on_hint) or support
        excl = excl_base | {support["id"]}
        minted_excl = excl | pre_all
        refreshed = dict(hint or {})
        if where is not None:
            refreshed["position"] = [where[0], where[1], 0.0]
        obj = transport_rematch(objects, held_id, refreshed, exclude=excl)
        if obj is None and hint:
            obj = transport_rematch(objects, held_id, hint, exclude=excl)
        evidence = (obj or {}).get("placementEvidence") or {}
        if transport_rests(obj, support, relation) and (clear or evidence.get("status") == "observed"):
            return True, obj, support
        # Identity-independent fallback: if the estimator replaced the released ID with a unique brand-new
        # post-release track (absent from pre_scene_ids) resting on support near where, verify that new track.
        need_minted = (
            obj is None
            or not transport_rests(obj, support, relation)
            or (not clear and obj.get("id") == held_id and evidence.get("status") != "observed")
        )
        if need_minted and pre_scene_ids is not None:
            minted_pool = [
                row for row in objects
                if row.get("id") not in minted_excl and row.get("id") != held_id
                and row.get("existence", 1.0) >= 0.5 and transport_rests(row, support, relation)
            ]
            if where is not None:
                minted_pool = [
                    row for row in minted_pool
                    if row.get("position") and len(row["position"]) >= 2
                    and transport_distance(row["position"][:2], where[:2]) <= 0.25
                ]
            minted = None
            if len(minted_pool) == 1:
                cand = minted_pool[0]
                hint_fp = float((hint or {}).get("footprint") or 0.0)
                fp_tol = max(0.05, 0.35 * hint_fp) if hint_fp > 0.0 else None
                if (transport_rematch([cand], None, refreshed, far=(where is None), loose=True) is not None
                        or (where is not None and (fp_tol is None or abs(transport_footprint(cand) - hint_fp) <= fp_tol))):
                    minted = cand
            elif len(minted_pool) > 1:
                m_cands = [
                    row for row in minted_pool
                    if transport_rematch([row], None, refreshed, far=(where is None), loose=False) is not None
                ]
                if len(m_cands) == 1:
                    minted = m_cands[0]
            if minted is not None:
                seen_ago = minted.get("lastSeenAgoS")
                if seen_ago is not None and float(seen_ago) <= 5.0:
                    return True, minted, support
                obj = minted
        if not clear and obj is not None and transport_rests(obj, support, relation):
            # Track rests on support: confirm visually in place with inspect + observe before driving base.
            inspect_seen = False
            try:
                insp = await ego.inspect(obj["id"])
                cov = (insp or {}).get("coverage") if isinstance(insp, dict) else None
                inspect_seen = bool(_finite_number(cov) and float(cov) >= 0.05)
            except Exception:  # noqa: BLE001
                pass
            if advisory:
                await transport_observe(ego)
            else:
                await ego.observe()
            fresh = await ego.summary()
            if transport_held(fresh) is not None:
                return False, None, support
            support2 = transport_rematch(fresh["objects"], support["id"], on_hint)
            obj2 = transport_rematch(fresh["objects"], obj["id"], refreshed, exclude=excl)
            if support2 is not None and obj2 is not None and transport_rests(obj2, support2, relation):
                ev2 = (obj2.get("placementEvidence") or {}).get("status")
                seen_ago = obj2.get("lastSeenAgoS")
                fresh_seen = inspect_seen and seen_ago is not None and float(seen_ago) <= 2.5
                if ev2 == "observed" or fresh_seen:
                    return True, obj2, support2
    return False, obj, support


async def transport_bind_id(ego, summary, selector, exclude=()):
    if selector is None:
        return summary, None, None
    summary, resolved, _support, _flags = await resolve_observed(
        ego, selector, exclude=exclude, summary=summary, survey=True,
    )
    held = transport_held(summary)
    if resolved["selected"] is not None:
        return summary, resolved["selected"], None
    if resolved["candidates"]:
        message = noted("ambiguous", "Choose one candidate by id or a decisive ordering.", resolved["candidates"])
        return summary, None, make_result(
            "ambiguous", message,
            candidates=resolved["candidates"], remaining=["select one candidate"], held_after=held,
        )
    return summary, None, make_result(
        "unknown", "No matching track is available.",
        remaining=["locate matching tracks"], held_after=held,
    )


def transport_requested_id(summary, selector):
    """The id a selector names when that id is explicit or the only match."""
    if not isinstance(selector, dict):
        return None
    if "id" in selector and not any(key in selector for key in ("category", "exclude", "on", "near", "order_by")):
        return selector["id"]
    resolved = resolve_selector(summary, selector)
    selected = resolved.get("selected")
    if isinstance(selected, dict) and selected.get("id"):
        return selected["id"]
    candidates = [row for row in resolved.get("candidates") or [] if isinstance(row, dict)]
    if len(candidates) == 1:
        return candidates[0].get("id")
    return None


async def transport_release_stranger(ego, summary, held_id, requested_id, destination):
    """Set down a track that is not the one this transfer asked for."""
    stranger = next((row for row in summary["objects"] if row.get("id") == held_id), None)
    home = None
    at = None
    if stranger is not None and stranger.get("on"):
        home = next((row for row in summary["objects"] if row.get("id") == stranger["on"]), None)
        if stranger.get("position"):
            at = [float(stranger["position"][0]), float(stranger["position"][1])]
    if home is None:
        home = destination
    if home is None:
        return summary, make_result(
            "blocked",
            f"The hand holds {held_id} instead of {requested_id}, and there is nowhere to set it down.",
            held_after=held_id,
            remaining=["set down the held track and grasp the requested one"],
            facts=[make_fact(
                f"The hand holds {held_id} instead of {requested_id}.", "observed",
                {"method": "ego.summary", "id": held_id, "t": summary.get("t")},
            )],
        )
    await transport_put_back(ego, home, at)
    summary = await ego.summary()
    still = transport_held(summary)
    if still not in (None, "unknown"):
        return summary, make_result(
            "blocked",
            f"The hand still holds {still} instead of {requested_id}.",
            held_after=still,
            remaining=["set down the held track and grasp the requested one"],
            facts=[make_fact(
                f"The hand holds {still} instead of {requested_id}.", "observed",
                {"method": "ego.summary", "id": still, "t": summary.get("t")},
            )],
        )
    return summary, None


async def _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
    """Read-only pre-pick route probe when an intervening barrier bisects source and destination."""
    obj_xy = _object_xy(obj)
    sup_xy = _object_xy(support)
    if obj_xy is None or sup_xy is None:
        return False
    if obj.get("on") == support.get("id") or transport_distance(obj_xy, sup_xy) <= 2.5:
        return False
    skip = {obj.get("id"), support.get("id")}
    if obj.get("on"):
        skip.add(obj.get("on"))
    boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids=skip)
    if not boxes:
        return False
    direct_gap, _, _ = transport_path_clearance([obj_xy, sup_xy], boxes)
    if direct_gap >= 0.35:
        return False
    ssz = support.get("sizeM") or support.get("extentM") or ()
    shx = float(ssz[0]) / 2.0 if len(ssz) >= 1 and _finite_number(ssz[0]) else 0.30
    shy = float(ssz[1]) / 2.0 if len(ssz) >= 2 and _finite_number(ssz[1]) else 0.30
    syaw = math.radians(float(support.get("yawDeg") or 0.0))
    diag_r = math.hypot(shx, shy)
    base_ang = math.atan2(obj_xy[1] - sup_xy[1], obj_xy[0] - sup_xy[0])
    all_boxes = transport_support_boxes(summary.get("objects") or (), exclude_ids={obj.get("id")})
    probed = 0
    infeasible_count = 0
    for off in (0.0, math.pi / 2.0, -math.pi / 2.0, math.pi, 0.75, -0.75):
        if probed >= 3:
            break
        ang = transport_wrap(base_ang + off)
        rel = ang - syaw
        edge_r = min(shx / max(abs(math.cos(rel)), 1e-6), shy / max(abs(math.sin(rel)), 1e-6), diag_r)
        stand_r = edge_r + 0.55
        vx = sup_xy[0] + stand_r * math.cos(ang)
        vy = sup_xy[1] + stand_r * math.sin(ang)
        if all_boxes and not transport_clear_of(all_boxes, vx, vy, 0.36):
            continue
        try:
            rcpt = await ego.predict("navigate", x=round(vx, 3), y=round(vy, 3), yaw=round(math.atan2(sup_xy[1] - vy, sup_xy[0] - vx), 4))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(rcpt, dict):
            continue
        probed += 1
        if rcpt.get("withinRiskLimit") or rcpt.get("feasible"):
            return False
        if rcpt.get("feasible") is False:
            infeasible_count += 1
    return probed > 0 and infeasible_count == probed


async def transport_fit_given(ego, item):
    """Pick, place and verify. Same waits as the deployed move."""
    await transport_await(ego)
    summary = await ego.summary()
    exclude = {str(value) for value in (item.get("exclude") or [])}
    summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"), exclude)
    if missing is not None:
        return missing
    exclude -= {obj["id"]}
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    hint = dict(item.get("hint") or transport_describe(obj) or {})
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    spot = item.get("spot")
    offset = item.get("offset")
    clearance = item.get("clearance")
    if item.get("fit") == "centred" and (clearance is None or float(clearance) == 0.0) and transport_footprint(support) >= 0.60:
        sup_pos = support.get("position") or ()
        if len(sup_pos) >= 2:
            sup_yaw = math.radians(float(support.get("yawDeg") or 0.0))
            cs, sn = math.cos(sup_yaw), math.sin(sup_yaw)
            for row in summary.get("objects") or ():
                if row.get("id") == obj["id"] or row.get("on") != support["id"] or row.get("existence", 1.0) < 0.5:
                    continue
                rpos = row.get("position") or ()
                if len(rpos) < 2:
                    continue
                dx, dy = float(rpos[0]) - float(sup_pos[0]), float(rpos[1]) - float(sup_pos[1])
                lx = cs * dx + sn * dy
                ly = -sn * dx + cs * dy
                if math.hypot(lx, ly) <= 0.15:
                    clearance = 0.02
                    break
    square = bool(item.get("square"))
    edge_keep = item.get("edge_keep")
    relation = item.get("relation") or "on"
    attempts = max(1, int(item.get("attempts") or 3))
    retain = item.get("retain")
    retain_support = item.get("retain_support")
    start_xy = list(obj["position"][:2]) if obj.get("position") else None
    alternates = [str(value) for value in (item.get("alternates") or []) if str(value) != support["id"]]
    source = obj.get("on")
    history = []
    missed = {}
    phantoms = set(exclude)
    orig_obj_id = obj["id"]
    placed_once = False
    before_on_support = set()
    before_scene_ids = set()
    last_where = None
    attempt = 0
    while attempt < attempts + min(len(phantoms - exclude), 2):
        attempt += 1
        summary = await ego.summary()
        held = transport_held(summary)
        if held not in (None, "unknown") and held != obj["id"]:
            summary, blocked = await transport_release_stranger(ego, summary, held, obj["id"], support)
            if blocked is not None:
                return blocked
            held = transport_held(summary)
        if held is None:
            rematch_excl = phantoms | (before_on_support - {orig_obj_id}) if placed_once else phantoms
            found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                     or transport_rematch(summary["objects"], obj["id"], hint, far=obj["id"] not in phantoms,
                                          exclude=rematch_excl))
            if found is None and obj["id"] in phantoms:
                anchor = support["id"] if source is None else source
                looked = next((row for row in summary["objects"] if row["id"] == anchor), support)
                await transport_view_approach(ego, summary, looked, 1.0)
                summary = await ego.summary()
                found = transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                if found is None:
                    return make_result(
                        "unknown", "The track was lost and nothing matching the hint is seen.",
                        held_after=transport_held(summary), remaining=["locate the track"],
                    )
            if found is None and source is not None:
                looked = next((row for row in summary["objects"] if row["id"] == source), None)
                if looked is not None:
                    await transport_view_approach(ego, summary, looked, 1.0)
                    summary = await ego.summary()
                    found = (transport_rematch(summary["objects"], obj["id"], hint, exclude=rematch_excl)
                             or transport_rematch(summary["objects"], obj["id"], hint, far=True, exclude=rematch_excl))
            if found is None:
                return make_result(
                    "unknown", "The track is not in the latest snapshot.",
                    held_after=transport_held(summary), remaining=["locate the track"],
                )
            obj = found
            hint["position"] = obj.get("position")
            if placed_once:
                sup_now = transport_rematch(summary["objects"], support["id"], on_hint) or support
                if transport_rests(obj, sup_now, relation) and (
                    obj["id"] == orig_obj_id or obj["id"] not in before_scene_ids
                ):
                    near_ok = (last_where is None or obj.get("position") is None
                               or transport_distance(obj["position"][:2], last_where[:2]) <= 0.25)
                    if near_ok:
                        await transport_observe(ego)
                        fresh_s = await ego.summary()
                        sup_now = transport_rematch(fresh_s["objects"], support["id"], on_hint) or sup_now
                        refreshed_obj = transport_rematch(fresh_s["objects"], obj["id"], hint, exclude=rematch_excl)
                        seen_ago = (refreshed_obj or {}).get("lastSeenAgoS")
                        if (refreshed_obj is not None and transport_rests(refreshed_obj, sup_now, relation)
                                and seen_ago is not None and float(seen_ago) <= 5.0):
                            ego.log(f"transfer: {refreshed_obj['id']} already rests on {sup_now['id']} after release; skipping re-pick")
                            return {
                                **make_result("complete", "The track rests on the destination.", held_after=None, facts=[make_fact(
                                    "The released track rests on the destination.", "observed",
                                    {"method": "ego.summary", "id": refreshed_obj["id"], "t": None},
                                )]),
                                "object": refreshed_obj["id"], "on": sup_now["id"], "position": refreshed_obj.get("position"),
                                "verified": True, "attempts": attempt,
                            }
            if attempt == 1 and not item.get("keep_held_on_failure"):
                if await _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
                    return make_result(
                        "blocked",
                        f"Destination {support['id']} is currently unreachable behind a barrier; map/route around the barrier first or pass keep_held_on_failure=true / use pick_object + move_base + place_held.",
                        held_after=None, remaining=["route around the barrier before transferring"],
                    )
            held, obj, why = await transport_pick_tracked(
                ego, obj, hint, attempt, rematch_excl,
                keep_contents=bool(item.get("keep_contents")),
                approach_yaw=item.get("approach_yaw_rad"),
                approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
            )
            if held is not None and retain:
                now = next((row for row in (await ego.summary())["objects"] if row["id"] == held), None)
                if now is not None and transport_label_rank(now, {"category": retain.get("label")}) == 0:
                    await transport_retain(ego, now, retain)
            if held is None:
                history.append({"attempt": attempt, "pick": obj["id"], "failed": why})
                if "missed" in str(why):
                    missed[obj["id"]] = missed.get(obj["id"], 0) + 1
                    if missed[obj["id"]] >= 2:
                        summary = await ego.summary()
                        await transport_view_approach(
                            ego, summary, obj, 0.9, 0.9 if missed[obj["id"]] == 2 else -0.9,
                        )
                        await transport_sleep(ego, 1.0)
                        still = next((row for row in (await ego.summary())["objects"] if row["id"] == obj["id"]
                                      and row.get("existence", 1.0) >= 0.5), None)
                        if still is None:
                            phantoms.add(obj["id"])
                        else:
                            missed[obj["id"]] = 0
                continue
        eff_yaw = item.get("yaw_rad") if item.get("yaw_rad") is not None else item.get("pose_yaw_rad")
        eff_yaw_mode = None if item.get("yaw_rad") is not None else item.get("pose_yaw_mode")
        if eff_yaw is None and item.get("face_toward") is not None:
            summary_now = await ego.summary()
            sup_now = transport_rematch(summary_now["objects"], support["id"], on_hint, held=transport_held(summary_now)) or support
            if spot is not None:
                place_xy = list(spot[:2])
            elif offset is not None and sup_now.get("position"):
                syaw = math.radians(float(sup_now.get("yawDeg") or 0.0))
                cs, sn = math.cos(syaw), math.sin(syaw)
                place_xy = [float(sup_now["position"][0]) + cs * float(offset[0]) - sn * float(offset[1]),
                            float(sup_now["position"][1]) + sn * float(offset[0]) + cs * float(offset[1])]
            else:
                place_xy = _object_xy(sup_now)
            eff_yaw, face_err = transport_face_toward_yaw(
                summary_now, place_xy, item["face_toward"],
                feature_axis_rad=float(item.get("feature_axis_rad", math.pi / 2.0)),
            )
            eff_yaw_mode = None
            if face_err is not None:
                return make_result(
                    "unknown", f"Could not resolve face_toward heading: {face_err}.",
                    held_after=transport_held(summary_now), remaining=["resolve face_toward target"],
                )
        pre_snap = await ego.summary()
        sup_pre = transport_rematch(pre_snap["objects"], support["id"], on_hint, held=held) or support
        before_scene_ids = {
            row["id"] for row in pre_snap["objects"]
            if row.get("id") and row.get("id") != held and row.get("existence", 1.0) >= 0.5
        }
        before_on_support = {
            row["id"] for row in pre_snap["objects"]
            if row.get("id") not in (held, sup_pre["id"]) and row.get("existence", 1.0) >= 0.5
            and (transport_rests(row, sup_pre, relation) or transport_rests(row, sup_pre, "on"))
        }
        job, support, receipt = await transport_place_given(
            ego, support, on_hint, spot, offset, clearance, square, edge_keep, hint, retain, retain_support,
            yaw=eff_yaw, yaw_mode=eff_yaw_mode, strict_offset=bool(item.get("strict_offset")),
        )
        if job is None and alternates:
            for alt_id in alternates:
                alt_snap = await ego.summary()
                alt = next((row for row in alt_snap["objects"] if row["id"] == alt_id), None)
                if alt is None:
                    continue
                ego.log(f"transfer: {support['id']} has no room; trying {alt_id}")
                alt_before = {
                    row["id"] for row in alt_snap["objects"]
                    if row.get("id") not in (held, alt["id"]) and row.get("existence", 1.0) >= 0.5
                    and (transport_rests(row, alt, relation) or transport_rests(row, alt, "on"))
                }
                alt_scene = {
                    row["id"] for row in alt_snap["objects"]
                    if row.get("id") and row.get("id") != held and row.get("existence", 1.0) >= 0.5
                }
                job, alt, receipt = await transport_place_given(
                    ego, alt, transport_describe(alt), None, None, clearance,
                )
                if job is not None:
                    support, on_hint = alt, dict(transport_describe(alt) or {})
                    before_on_support = alt_before
                    before_scene_ids = alt_scene
                    break
        if job is None:
            history.append({"attempt": attempt, "place": support["id"], "failed": transport_short(receipt or {})})
            continue
        where = None
        plan = (receipt or {}).get("plan") or {}
        if isinstance(plan.get("spot"), list):
            where = plan["spot"]
        elif spot is not None:
            where = spot
        if transport_held(await ego.summary()) is None:
            placed_once = True
            last_where = where
        ok, landed, support = await transport_verify(
            ego, held, hint, support, on_hint, where, relation, advisory=False,
            exclude_ids=before_on_support, pre_scene_ids=before_scene_ids,
        )
        if ok:
            return {
                **make_result("complete", "The track rests on the destination.", held_after=None, facts=[make_fact(
                    "The released track rests on the destination.", "observed",
                    {"method": "ego.summary", "id": landed["id"], "t": None},
                )]),
                "object": landed["id"], "on": support["id"], "position": landed.get("position"),
                "verified": True, "attempts": attempt,
            }
        still = transport_held(await ego.summary())
        history.append({"attempt": attempt, "place": support["id"], "failed": "not verified", "holding": still})
        if landed is not None:
            obj = landed
            hint["position"] = landed.get("position")
    summary = await ego.summary()
    if transport_held(summary) is not None and source and not item.get("keep_held_on_failure"):
        back = next((row for row in summary["objects"] if row["id"] == source), None)
        if back is not None:
            ego.log(f"transfer failed: putting the held track back on {source}")
            job = None
            if start_xy is not None and transport_inside({"position": start_xy}, back, -0.05):
                cx, cy = back["position"][0], back["position"][1]
                distance = math.dist(start_xy, [cx, cy])
                scale = min(0.06, distance) / distance if distance > 1e-6 else 0.0
                nudged = [start_xy[0] + scale * (cx - start_xy[0]), start_xy[1] + scale * (cy - start_xy[1])]
                job, _, _ = await transport_place_given(
                    ego, back, transport_describe(back), nudged, None, 0.0,
                )
            if job is None:
                await transport_place_given(ego, back, transport_describe(back), None, None, None)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not verified on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )


async def transport_execute(ego, skill, key, thing, hint, extra=None, look_distance=1.0):
    """Predict and run. A risky prediction looks once, then predicts again."""
    extra = dict(extra or {})
    receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
    if not receipt.get("feasible") and any("unknown" in str(item) for item in receipt.get("issues") or []):
        fresh = transport_rematch((await ego.summary())["objects"], thing["id"], hint)
        if fresh is not None:
            ego.log(f"{skill}: rematched {thing['id']} -> {fresh['id']}")
            thing = fresh
            receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
    if not receipt.get("withinRiskLimit"):
        ego.log(f"{skill} on {thing['id']}: {transport_short(receipt)}; observing closer")
        summary = await ego.summary()
        await transport_view_approach(ego, summary, thing, look_distance)
        for _ in range(3):
            thing = transport_rematch((await ego.summary())["objects"], thing["id"], hint) or thing
            receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
            if receipt.get("withinRiskLimit"):
                break
            await transport_sleep(ego, 1.0)
    if not receipt.get("withinRiskLimit"):
        return None, thing, receipt
    try:
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    except SkillError as exc:
        ego.log(f"{skill}: receipt refused ({str(exc)[:100]}); predicting again")
        receipt = await ego.predict(skill, **{key: thing["id"]}, **extra)
        if not receipt.get("withinRiskLimit"):
            return None, thing, receipt
        job = await transport_finish(ego, receipt, 600.0, 6, 300.0)
    ego.log(f"{skill} {thing['id']}: {job.get('state')} {str(job.get('message'))[:160]}")
    return job, thing, receipt


async def transport_place_free(ego, support, hint, offset):
    offsets = [offset] if offset is not None else [None, [0.08, 0.0], [-0.08, 0.0], [0.0, 0.08], [0.0, -0.08]]
    summary = await ego.summary()
    held_id = transport_held(summary)
    held_row = next((row for row in summary.get("objects") or () if row.get("id") == held_id), None)
    close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
    job = None
    receipt = None
    for off in offsets[:3]:
        extra = {"offset": off} if off is not None else {}
        if close_rel:
            extra["closeRelease"] = True
        job, support, receipt = await transport_execute(ego, "place", "on", support, hint, extra, 1.1)
        if job is not None and job.get("state") == "succeeded":
            return job, support
        if transport_held(await ego.summary()) is None:
            return job, support
        if job is None:
            ego.log(f"place on {support['id']} offset={off}: {transport_short(receipt)}")
    return job, support


async def transport_fit_free(ego, item):
    """Carry onto a support. The first place omits the offset unless the caller set one."""
    await transport_await(ego)
    summary = await ego.summary()
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    support = transport_rematch(summary["objects"], support["id"], on_hint) or support
    source_selector = item.get("source")
    held = transport_held(summary)
    resting = [row for row in summary["objects"] if row["id"] != support["id"] and transport_rests(row, support, "on")]
    if held is None and not source_selector and resting:
        wanted = None
        if item.get("object"):
            wanted = {row["id"] for row in resolve_selector(summary, item["object"])["candidates"]}
        matched = [row for row in resting if wanted is None or row["id"] in wanted]
        if matched:
            return make_result(
                "complete", "A matching track already rests on the destination.",
                held_after=None, candidates=[matched[0]],
            )
    attempts = max(1, int(item.get("attempts") or 3))
    look_first = item.get("look_first") or "auto"
    offset = item.get("offset")
    relation = item.get("relation") or "on"
    history = []
    source = None
    last = None
    hint = dict(item.get("hint") or {})
    for attempt in range(1, attempts + 1):
        summary = await ego.summary()
        held = transport_held(summary)
        if held not in (None, "unknown"):
            requested = transport_requested_id(summary, item.get("object"))
            if requested is not None and held != requested:
                summary, blocked = await transport_release_stranger(
                    ego, summary, held, requested, support,
                )
                if blocked is not None:
                    return blocked
                held = transport_held(summary)
        if held is not None:
            held_id = held
            ego.log(f"attempt {attempt}: already holding {held}")
        else:
            summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"))
            if missing is not None and last is not None:
                obj = transport_rematch(summary["objects"], last.get("id"), hint) 
            if obj is None:
                return missing or make_result(
                    "unknown", "No matching track is available.",
                    held_after=held, remaining=["locate matching tracks"],
                )
            if source_selector and attempt == 1:
                summary, source, _ = await transport_bind_id(ego, summary, source_selector)
            elif source is None and obj.get("on"):
                source = next((row for row in summary["objects"] if row["id"] == obj["on"]), None)
            hint = dict(item.get("hint") or transport_describe(obj) or {})
            if attempt == 1 and not item.get("keep_held_on_failure"):
                if await _transfer_dest_blocked_by_barrier(ego, summary, obj, support):
                    return make_result(
                        "blocked",
                        f"Destination {support['id']} is currently unreachable behind a barrier; map/route around the barrier first or pass keep_held_on_failure=true / use pick_object + move_base + place_held.",
                        held_after=None, remaining=["route around the barrier before transferring"],
                    )
            stale = (obj.get("uncertaintyM") or 0.0) > 0.02 or (obj.get("lastSeenAgoS") or 0.0) > 30.0
            if look_first == "always" or attempt > 1 or (look_first == "auto" and stale):
                await transport_view_approach(ego, summary, obj, 0.9)
                summary = await ego.summary()
                obj = transport_rematch(summary["objects"], obj["id"], hint) or obj
            last = obj
            excl = {str(v) for v in (item.get("exclude") or ())}
            if item.get("keep_contents") or excl or item.get("approach_yaw_rad") is not None:
                picked_id, obj, _why = await transport_pick_tracked(
                    ego, obj, hint, attempt, excl,
                    keep_contents=bool(item.get("keep_contents")),
                    approach_yaw=item.get("approach_yaw_rad"),
                    approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
                )
                last = obj
                summary = await ego.summary()
                if picked_id is None:
                    if transport_held(summary) not in (None, "unknown"):
                        return make_result(
                            "blocked", f"Pick aborted to protect container contents: {_why}",
                            held_after=transport_held(summary), remaining=["recover held item and retry"],
                        )
                    held_id = None
                else:
                    held_id = transport_held(summary)
            else:
                job, obj, receipt = await transport_execute(ego, "pick", "target", obj, hint, None, 0.9)
                last = obj
                summary = await ego.summary()
                held_id = transport_held(summary)
            if held_id is None:
                history.append({"attempt": attempt, "pick": obj["id"]})
                continue
        pre_free = await ego.summary()
        sup_pre_f = transport_rematch(pre_free["objects"], support["id"], on_hint, held=held_id) or support
        before_scene_f = {
            row["id"] for row in pre_free["objects"]
            if row.get("id") and row.get("id") != held_id and row.get("existence", 1.0) >= 0.5
        }
        before_on_sup_f = {
            row["id"] for row in pre_free["objects"]
            if row.get("id") not in (held_id, sup_pre_f["id"]) and row.get("existence", 1.0) >= 0.5
            and (transport_rests(row, sup_pre_f, relation) or transport_rests(row, sup_pre_f, "on"))
        }
        job, support = await transport_place_free(ego, support, on_hint, offset)
        verify_hint = hint
        if not verify_hint:
            held_row = next((row for row in summary["objects"] if row.get("id") == held_id), None)
            verify_hint = transport_describe(held_row) or {}
        ok, placed, support = await transport_verify(
            ego, held_id, verify_hint, support, on_hint, None, relation, advisory=True,
            exclude_ids=before_on_sup_f, pre_scene_ids=before_scene_f,
        )
        if ok:
            return {
                **make_result("complete", "The track rests on the destination.", held_after=None),
                "object": placed["id"], "on": support["id"], "attempts": attempt,
                "position": placed.get("position"), "verified": True,
            }
        history.append({"attempt": attempt, "failed": "not verified"})
        last = placed if placed is not None else support
    summary = await ego.summary()
    if transport_held(summary) is not None and not item.get("keep_held_on_failure"):
        down = source
        fallback = item.get("fallback")
        if isinstance(fallback, list) and fallback:
            kind = fallback[0]
            if kind.get("kind") == "support":
                summary, down, _ = await transport_bind_id(ego, summary, kind.get("selector"))
        if down is not None:
            ego.log(f"transfer failed: putting the held track down on {down['id']}")
            await transport_place_free(ego, down, transport_describe(down), None)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not verified on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )


def transport_front_candidates(support, me, held_half):
    """Offsets inside the edge that faces me."""
    size = transport_size(support)
    half = [size[0] / 2, size[1] / 2]
    local = transport_support_local(support, me)
    axis = 0 if abs(local[0]) / max(half[0], 1e-3) >= abs(local[1]) / max(half[1], 1e-3) else 1
    other = 1 - axis
    keep = held_half + 0.05
    if half[axis] <= keep or half[other] <= keep:
        return []
    inner = 2 * half[axis] - keep
    depths = []
    for depth in (0.30, 0.24, 0.36):
        depth = round(max(keep, min(inner, depth)), 3)
        if depth not in depths:
            depths.append(depth)
    limit = max(0.0, half[other] - held_half - 0.12)
    base = max(-limit, min(limit, local[other]))
    along = []
    for shift in (0.0, -0.25, 0.25, -0.5, 0.5, -limit - base, limit - base):
        value = round(max(-limit, min(limit, base + shift)), 3)
        if all(abs(value - previous) > 0.05 for previous in along):
            along.append(value)
    out = []
    for value in along:
        for depth in depths:
            off = [0.0, 0.0]
            off[axis] = round((1.0 if local[axis] >= 0 else -1.0) * (half[axis] - depth), 3)
            off[other] = value
            out.append(off)
    return out


def transport_facing_yaw(support, me):
    size = transport_size(support)
    half = [size[0] / 2, size[1] / 2]
    local = transport_support_local(support, me)
    axis = 0 if abs(local[0]) / max(half[0], 1e-3) >= abs(local[1]) / max(half[1], 1e-3) else 1
    normal = [0.0, 0.0]
    normal[axis] = 1.0 if local[axis] >= 0 else -1.0
    yaw = math.radians(support.get("yawDeg") or 0.0)
    wx = math.cos(yaw) * normal[0] - math.sin(yaw) * normal[1]
    wy = math.sin(yaw) * normal[0] + math.cos(yaw) * normal[1]
    return math.atan2(-wy, -wx)


def transport_over(obj, support, margin):
    if obj.get("position") is None or support.get("position") is None:
        return False
    local = transport_support_local(support, obj["position"])
    size = transport_size(support)
    return abs(local[0]) <= size[0] / 2 - margin and abs(local[1]) <= size[1] / 2 - margin


async def transport_seen_on(ego, support, want_id, selector, summary_objects=None):
    await ego.observe()
    summary = await ego.summary()
    if transport_held(summary) is not None:
        return None
    support = next((row for row in summary["objects"] if row["id"] == support["id"]), None)
    if support is None or support.get("position") is None:
        return None
    top = support["position"][2] + transport_size(support)[2] / 2
    matches = {want_id} if want_id else set()
    if selector:
        matches.update(row["id"] for row in resolve_selector(summary, selector)["candidates"])
    for row in summary["objects"]:
        if row["id"] not in matches or (row.get("lastSeenAgoS") or 0.0) > 8.0 or row.get("position") is None:
            continue
        half = max(transport_size(row)[:2]) / 2
        if transport_over(row, support, max(0.0, half - 0.02)) and row["position"][2] >= top - 0.03:
            return row
    return None


async def transport_place_front(ego, support, me, on_hint):
    fallback = None
    close_rel = False
    for look in range(3):
        summary = await ego.summary()
        support = transport_rematch(summary["objects"], support["id"], on_hint) or \
            next((row for row in summary["objects"] if row["id"] == support["id"]), None)
        if support is None:
            return None, None
        held_row = next((row for row in summary["objects"] if row["id"] == transport_held(summary)), None)
        close_rel = bool(held_row and "pourable" in (held_row.get("affordances") or ()))
        held_half = max(transport_size(held_row)[:2]) / 2 if held_row else 0.08
        want = transport_facing_yaw(support, me)
        best = None
        for index, off in enumerate(transport_front_candidates(support, me, held_half) + [None]):
            extra = {"offset": off} if off is not None else {}
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            plan = receipt.get("plan") or {}
            if not receipt.get("withinRiskLimit"):
                continue
            dock_yaw = plan.get("yaw")
            front = dock_yaw is None or abs(transport_wrap(float(dock_yaw) - want)) <= 0.6
            tilt = abs(float(plan.get("wristPitch") or 0.0))
            if not front:
                fallback = fallback or off or "none"
                continue
            key = (round(tilt, 2), index)
            if best is None or key < best[0]:
                best = (key, off)
        if best is not None:
            off = best[1]
            extra = {"offset": off} if off is not None else {}
            if close_rel:
                extra["closeRelease"] = True
            receipt = await ego.predict("place", on=support["id"], **extra)
            if receipt.get("withinRiskLimit"):
                try:
                    return await transport_finish(ego, receipt, 900.0, 4, 300.0), support
                except SkillError as exc:
                    ego.log(f"place receipt refused: {str(exc)[:120]}")
        if look < 2:
            summary = await ego.summary()
            await transport_view_approach(ego, summary, support, 1.1 + 0.3 * look)
    if fallback is not None:
        extra = {"offset": fallback} if fallback != "none" else {}
        if close_rel:
            extra["closeRelease"] = True
        receipt = await ego.predict("place", on=support["id"], **extra)
        if receipt.get("withinRiskLimit"):
            return await transport_finish(ego, receipt, 900.0, 4, 300.0), support
    return None, support


async def transport_fit_front(ego, item):
    """Place on the facing edge. The reference point is the robot position from before the carry."""
    summary = await ego.summary()
    summary, support, missing = await transport_bind_id(ego, summary, item.get("destination"))
    if missing is not None:
        return missing
    me = [summary["self"]["x"], summary["self"]["y"]]
    on_hint = dict(item.get("on_hint") or transport_describe(support) or {})
    seen = await transport_seen_on(ego, support, None, item.get("object"))
    if seen is not None:
        return make_result("complete", "A matching track already rests on the destination.", held_after=None)
    attempts = max(1, int(item.get("attempts") or 2))
    want_id = None
    for attempt in range(1, attempts + 1):
        summary = await ego.summary()
        held = transport_held(summary)
        named = transport_requested_id(summary, item.get("object"))
        if held not in (None, "unknown") and named is not None and held != named:
            summary, blocked = await transport_release_stranger(ego, summary, held, named, support)
            if blocked is not None:
                return blocked
            held = transport_held(summary)
        want_id = held or want_id
        if held is None:
            summary, obj, missing = await transport_bind_id(ego, summary, item.get("object"), {support["id"]})
            if obj is None:
                return missing
            home = None
            if obj.get("position"):
                home = [float(obj["position"][0]), float(obj["position"][1])]
            picked = await transport_pick_direct(
                ego, summary, obj, attempts=1, home=home,
                approach_yaw=item.get("approach_yaw_rad"),
                approach_tol_rad=float(item.get("approach_tol_rad") or 0.2618),
            )
            if picked.get("status") != "complete":
                continue
            want_id = transport_held(await ego.summary()) or obj["id"]
        job, support = await transport_place_front(ego, support, me, on_hint)
        if job is None or support is None:
            continue
        seen = await transport_seen_on(ego, support, want_id, item.get("object"))
        if seen is None:
            summary = await ego.summary()
            await transport_view_approach(ego, summary, support, 1.1)
            seen = await transport_seen_on(ego, support, want_id, item.get("object"))
        if seen is not None:
            return {
                **make_result("complete", "The track was seen on the destination.", held_after=None),
                "object": seen["id"], "on": support["id"], "position": seen.get("position"),
                "attempts": attempt, "verified": True,
            }
    summary = await ego.summary()
    if transport_held(summary) is not None and not item.get("keep_held_on_failure"):
        ego.log("transfer failed: setting the held track down")
        fresh = await ego.summary()
        support = transport_rematch(fresh["objects"], support["id"], on_hint) or support
        await transport_place_reach(ego, fresh, support)
    summary = await ego.summary()
    return make_result(
        "blocked", "The track was not seen on the destination.",
        held_after=transport_held(summary), remaining=["repeat the transfer"],
    )


async def transport_fit_centred(ego, item):
    """Centred release: squared to the support first, then the grasped heading."""
    attempts = max(1, int(item.get("attempts") or 2))
    summary = await ego.summary()
    if transport_held(summary) is None:
        summary, obj, _ = await transport_bind_id(ego, summary, item.get("object"))
        summary, support, _ = await transport_bind_id(ego, summary, item.get("destination"))
        if obj is not None and support is not None and transport_rests(obj, support, "centred"):
            return make_result("complete", "The track already rests on the destination.", held_after=None)
    last = None
    for square in (True, False)[:attempts]:
        forced = dict(item)
        forced.update({
            "offset": [0.0, 0.0], "clearance": 0.0, "edge_keep": 0.04, "square": square,
            "relation": "centred", "attempts": 2, "fit": "given",
        })
        last = await transport_fit_given(ego, forced)
        if last.get("status") == "complete":
            return last
    return last or make_result("blocked", "The track was not centred on the destination.", remaining=["repeat the transfer"])


async def transport_run_transfer(ego, item):
    item = dict(item)
    pose = item.get("placement")
    if isinstance(pose, dict) and pose.get("mode") == "relative":
        summary = await ego.summary()
        resolved = resolve_placement(summary, pose)
        if resolved.get("status") != "complete":
            return resolved
        mapped = resolved.get("pose") or {}
        if mapped.get("xy") is not None:
            item["spot"] = [float(mapped["xy"][0]), float(mapped["xy"][1])]
            item["strict_offset"] = True
        if mapped.get("yaw_rad") is not None and "yaw_rad" not in item:
            item["pose_yaw_rad"] = float(mapped["yaw_rad"])
            item["pose_yaw_mode"] = "map"
    constraints = item.get("constraints") or {}
    keys = item.get("constraints_set") or set()
    if "max_retries" in keys:
        cap = int(constraints["max_retries"]) + 1
        item["attempts"] = min(int(item.get("attempts") or cap), cap)
    if "approach_side" in keys and constraints.get("approach_side") not in (None, "auto"):
        summary = await ego.summary()
        return make_result(
            "unknown", "The requested approach side has no established front frame.",
            held_after=transport_held(summary),
        )
    if "keep_upright" in keys and constraints.get("keep_upright"):
        summary = await ego.summary()
        issue = transport_upright_issue(summary)
        if issue:
            return make_result("unknown", issue, held_after=transport_held(summary))
    if "time_budget_s" in keys and constraints.get("time_budget_s") is not None:
        summary = await ego.summary()
        clock = await ego.summary()
        issue = transport_budget_issue(summary.get("t"), clock.get("t"), constraints["time_budget_s"])
        if issue:
            return make_result("unknown", issue, held_after=transport_held(clock))
    fit = item.get("fit") or "given"
    if item.get("face_toward") is not None and fit in ("free", "front"):
        fit = "given"
    if fit == "free":
        return await transport_fit_free(ego, item)
    if fit == "front":
        return await transport_fit_front(ego, item)
    if fit == "centred":
        return await transport_fit_centred(ego, item)
    return await transport_fit_given(ego, item)
