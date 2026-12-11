"""当晚排练单：场号登记、覆盖度选名额、场号粘滞版次与停发控制。

故事里的业务规则在这里落为可复核的领域行为：

* 值班员登记每场的 ``session``（场号）、``centre``（场馆）、``piece``（曲目）；
* 两场试用名额中一场是已答应的东馆《送别》第一场，第二场按
  “多覆盖一个馆或一种曲目、另一项不吃亏、不浪费名额”的规则挑选；
* 场次一旦确定版次（尤其开排后），任一台琴谱架凭原场号查询都路由到同一
  索引代际，断线重试不改换版次——路由依据是排练单上的粘滞指针，而不是
  按琴谱架/访问者哈希的灰度桶；
* 中途停发试用名额后，已开排场次保留原版次，新开场次一律用原版；
* 检索仍走 ``domain.search`` 的实时资格重验，晚到的撤回只让报告消失，
  不改变响应里的版次。
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from itertools import combinations
from pathlib import Path
from time import perf_counter_ns
from unicodedata import normalize

from domain.inputs import fail, rows
from domain.search import query_generation, tokenize

DEFAULT_NIGHT = "tonight"
DEFAULT_LIVE_GENERATION = "base"
STORY_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "rehearsal_day.json"

# 同一个场号在请求里可能以不同的键名出现；规范化时按优先级取第一个。
SESSION_KEYS = ("session", "session_id", "rehearsal", "rehearsal_id",
                "rehearsal_session", "show", "show_id", "slot", "slot_id",
                "program_session", "场号", "场次")
CENTRE_KEYS = ("centre", "center", "venue", "venue_name", "hall", "hall_name",
               "site", "场馆", "馆")
PIECE_KEYS = ("piece", "piece_name", "repertoire", "repertoire_name",
              "composition", "track", "song", "music", "work", "曲目")
NIGHT_KEYS = ("night", "evening", "program_id")
STAND_KEYS = ("stand", "stand_id", "music_stand", "stand_name", "device", "琴谱架")
GENERATION_KEYS = ("generation", "version", "index_generation", "generation_id")
TRIAL_KEYS = ("trial", "is_trial", "new_version", "use_new_index")
PROMISED_KEYS = ("promised", "promise", "locked", "agreed")
PRIORITY_KEYS = ("priority", "objective", "metric_order", "coverage_order")


def now_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _first(body, keys):
    if isinstance(keys, str):
        keys = (keys,)
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return None


def require_text(body, keys, maximum=160):
    raw = _first(body, keys)
    if not isinstance(raw, str):
        fail(f"{keys[0]} requires text", 400, "invalid_input")
    value = normalize("NFKC", raw).strip()
    if not value or len(value) > maximum or any(ord(ch) < 32 for ch in value):
        fail(f"{keys[0]} contains invalid text", 400, "invalid_input")
    return value


def optional_text(body, keys, default=None, maximum=160):
    raw = _first(body, keys)
    return default if raw is None else require_text(body, keys, maximum)


def optional_int(body, keys, default, minimum=0, maximum=10**9):
    raw = _first(body, keys)
    if raw is None:
        return default
    if type(raw) is not int or not minimum <= raw <= maximum:
        fail(f"{keys[0]} requires an integer within [{minimum}, {maximum}]", 400, "invalid_input")
    return raw


def optional_flag(body, keys, default=False):
    raw = _first(body, keys)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if type(raw) is int and raw in (0, 1):
        return bool(raw)
    fail(f"{keys[0]} requires a boolean", 400, "invalid_input")


def require_ready_generation(conn, generation):
    row = conn.execute(
        "SELECT state FROM generations WHERE generation=?", (generation,)
    ).fetchone()
    if row is None or row["state"] != "ready":
        fail("Publication needs a ready index generation", code="not_ready")


# ---------------------------------------------------------------------------
# 当晚场次控制
# ---------------------------------------------------------------------------

def get_night(conn, night, required=True):
    row = conn.execute("SELECT * FROM rehearsal_nights WHERE night=?", (night,)).fetchone()
    if row is None and required:
        fail("Rehearsal night is not registered", 404, "missing_record")
    return row


def ensure_night(conn, night):
    row = get_night(conn, night, required=False)
    if row is None:
        conn.execute(
            """INSERT INTO rehearsal_nights
               (night, total_sessions, trial_quota, stands_per_session, live_generation)
               VALUES (?, 120, 60, 4, ?)""",
            (night, DEFAULT_LIVE_GENERATION),
        )
        row = get_night(conn, night)
    return row


def night_payload(row):
    return dict(row)


def open_night(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    total = optional_int(body, ("total", "total_sessions", "sessions"), 120, 1, 100000)
    default_quota = total // 2
    quota = optional_int(body, ("quota", "trial_quota", "slots"), default_quota, 0, total)
    stands = optional_int(body, ("stands", "stands_per_session", "stand_count"), 4, 1, 32)
    live = optional_text(body, ("live_generation", "live", "original_generation"),
                          DEFAULT_LIVE_GENERATION)
    gray = optional_text(body, ("gray_generation", "gray", "new_generation"), None)
    conn.execute(
        """INSERT INTO rehearsal_nights
           (night, total_sessions, trial_quota, stands_per_session,
            live_generation, gray_generation)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (night, total, quota, stands, live, gray),
    )
    return night_payload(get_night(conn, night))


def night_record(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    return night_payload(get_night(conn, night))


def trial_status(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    nrow = get_night(conn, night)
    totals = conn.execute(
        """SELECT count(*) AS sessions,
                  coalesce(sum(trial),0) AS trials,
                  coalesce(sum(CASE WHEN state='running' THEN 1 ELSE 0 END),0) AS running,
                  coalesce(sum(CASE WHEN state='finished' THEN 1 ELSE 0 END),0) AS finished,
                  coalesce(sum(CASE WHEN generation IS NULL THEN 1 ELSE 0 END),0) AS unpinned
           FROM rehearsals WHERE night=?""",
        (night,),
    ).fetchone()
    halls = [r["centre"] for r in conn.execute(
        "SELECT DISTINCT centre FROM rehearsals WHERE night=? AND trial=1 ORDER BY centre", (night,)
    )]
    pieces = [r["piece"] for r in conn.execute(
        "SELECT DISTINCT piece FROM rehearsals WHERE night=? AND trial=1 ORDER BY piece", (night,)
    )]
    used = totals["trials"]
    return {
        **night_payload(nrow),
        "registered": totals["sessions"],
        "running": totals["running"],
        "finished": totals["finished"],
        "unpinned": totals["unpinned"],
        "trial_used": used,
        "trial_remaining": max(0, nrow["trial_quota"] - used),
        "halls": len(halls),
        "pieces": len(pieces),
        "halls_covered": halls,
        "pieces_covered": pieces,
    }


def stop_issuance(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    nrow = get_night(conn, night)
    if nrow["state"] == "stopped":
        return {**night_payload(nrow), "already_stopped": True}
    conn.execute(
        "UPDATE rehearsal_nights SET state='stopped', revision=revision+1, stopped_at=? WHERE night=?",
        (now_text(), night),
    )
    return {**night_payload(get_night(conn, night)), "already_stopped": False}


# ---------------------------------------------------------------------------
# 排练单登记与查询
# ---------------------------------------------------------------------------

def rehearsal_payload(row, night_row=None):
    payload = dict(row)
    if row["generation"]:
        payload["resolved_generation"] = row["generation"]
    else:
        payload["resolved_generation"] = (
            night_row["live_generation"] if night_row is not None else DEFAULT_LIVE_GENERATION
        )
    return payload


def get_rehearsal(conn, night, session):
    row = conn.execute(
        "SELECT * FROM rehearsals WHERE night=? AND session=?", (night, session)
    ).fetchone()
    if row is None:
        fail("Rehearsal session is not on the night list", 404, "missing_record")
    return row


def register_one(conn, item, default_night=DEFAULT_NIGHT):
    if not isinstance(item, dict):
        fail("Each rehearsal must be an object", 400, "invalid_input")
    night = optional_text(item, NIGHT_KEYS, default_night)
    session = require_text(item, SESSION_KEYS)
    centre = require_text(item, CENTRE_KEYS)
    piece = require_text(item, PIECE_KEYS)
    ordinal = optional_int(item, ("ordinal", "order", "sequence", "index"), 0, 0, 10**6)
    stands = optional_int(item, ("stands", "stands_per_session", "stand_count"),
                          4, 1, 32)
    promised = optional_flag(item, PROMISED_KEYS, False)
    ensure_night(conn, night)
    conn.execute(
        """INSERT INTO rehearsals
           (night, session, centre, piece, ordinal, stands, promised)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (night, session, centre, piece, ordinal, stands, 1 if promised else 0),
    )
    row = get_rehearsal(conn, night, session)
    generation = optional_text(item, GENERATION_KEYS, None)
    if generation is not None:
        make_trial = optional_flag(item, TRIAL_KEYS, True)
        row = pin_version(conn, {"night": night, "session": session,
                                 "generation": generation, "trial": make_trial}, None)
    return rehearsal_payload(row, get_night(conn, night))


def register_rehearsal(conn, body, role):
    payload = register_one(conn, body)
    # 与 register-room 等登记命令一致：业务记录字段直接平铺在响应里。
    return {**payload, "registered": True, "found": True}


def register_many(conn, body, role):
    items = _first(body, ("sessions", "rehearsals", "items", "list"))
    if not isinstance(items, list) or not items:
        fail("sessions must be a non-empty list", 400, "invalid_input")
    default_night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    records = [register_one(conn, item, default_night) for item in items]
    night = records[0]["night"] if records else default_night
    return {"night": night, "registered": len(records), "records": records}


def rehearsal_record(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    session = require_text(body, SESSION_KEYS)
    row = get_rehearsal(conn, night, session)
    return {**rehearsal_payload(row, get_night(conn, night)), "found": True}


def rehearsal_list(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    clauses = ["night=?"]
    params = [night]
    centre = optional_text(body, CENTRE_KEYS, None)
    if centre is not None:
        clauses.append("centre=?")
        params.append(centre)
    piece = optional_text(body, PIECE_KEYS, None)
    if piece is not None:
        clauses.append("piece=?")
        params.append(piece)
    state = optional_text(body, ("state", "lifecycle"), None)
    if state is not None:
        if state not in ("scheduled", "running", "finished"):
            fail("state must be scheduled, running or finished", 400, "invalid_input")
        clauses.append("state=?")
        params.append(state)
    trial_raw = _first(body, ("trial", "is_trial"))
    if trial_raw is not None:
        clauses.append("trial=?")
        params.append(1 if optional_flag(body, ("trial", "is_trial"), False) else 0)
    where = " AND ".join(clauses)
    limit = optional_int(body, ("limit", "page_size"), 100, 1, 100000)
    total = conn.execute(f"SELECT count(*) FROM rehearsals WHERE {where}", params).fetchone()[0]
    data = rows(
        conn,
        f"SELECT * FROM rehearsals WHERE {where} ORDER BY ordinal, session LIMIT ?",
        (*params, limit),
    )
    return {
        "records": data,
        "count": len(data),
        "total": total,
        "truncated": len(data) < total,
    }


def coverage(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    get_night(conn, night)
    by_centre = rows(
        conn,
        """SELECT centre, count(*) AS sessions, sum(trial) AS trials
           FROM rehearsals WHERE night=? GROUP BY centre ORDER BY centre""",
        (night,),
    )
    by_piece = rows(
        conn,
        """SELECT piece, count(*) AS sessions, sum(trial) AS trials
           FROM rehearsals WHERE night=? GROUP BY piece ORDER BY piece""",
        (night,),
    )
    trials = rows(
        conn,
        """SELECT session, centre, piece, generation, state, promised
           FROM rehearsals WHERE night=? AND trial=1 ORDER BY ordinal, session""",
        (night,),
    )
    halls = sorted({item["centre"] for item in trials})
    pieces = sorted({item["piece"] for item in trials})
    return {
        "night": night,
        "halls": len(halls),
        "pieces": len(pieces),
        "halls_covered": halls,
        "pieces_covered": pieces,
        "by_centre": by_centre,
        "by_piece": by_piece,
        "trials": trials,
        "count": len(trials),
    }


# ---------------------------------------------------------------------------
# 覆盖度选名额（四场排练的名额裁决）
# ---------------------------------------------------------------------------

def normalize_candidate(item):
    if not isinstance(item, dict):
        fail("Each candidate must be an object", 400, "invalid_input")
    return {
        "session": require_text(item, SESSION_KEYS),
        "centre": require_text(item, CENTRE_KEYS),
        "piece": require_text(item, PIECE_KEYS),
        "ordinal": optional_int(item, ("ordinal", "order", "sequence"), 0, 0, 10**6),
        "promised": optional_flag(item, PROMISED_KEYS, False),
    }


def _coverage(candidates):
    return {c["centre"] for c in candidates}, {c["piece"] for c in candidates}


def select_allocation(candidates, quota=2, fixed=None, priority="halls"):
    """Pick ``quota`` sessions containing every promised/fixed session.

    The objective is lexicographic coverage in the stakeholder order given by
    the story: 馆（curator）first, 曲目（concertmaster）second, unless
    ``priority='pieces'``. A candidate that adds neither a hall nor a piece
    over the promised baseline is the wasted slot the rule forbids.
    """
    if priority not in ("halls", "pieces"):
        fail("priority must be 'halls' or 'pieces'", 400, "invalid_input")
    if type(quota) is not int or quota < 1:
        fail("quota requires a positive integer", 400, "invalid_input")
    candidates = [normalize_candidate(c) for c in candidates]
    if not candidates:
        fail("No rehearsal candidates supplied", 404, "missing_record")

    fixed_ids = set()
    if fixed is not None:
        if isinstance(fixed, str):
            fixed_ids.add(fixed)
        elif isinstance(fixed, (list, tuple, set)):
            fixed_ids.update(str(item) for item in fixed)
        else:
            fail("fixed must be a session id or a list of ids", 400, "invalid_input")
    fixed_ids.update(c["session"] for c in candidates if c["promised"])

    fixed_list = [c for c in candidates if c["session"] in fixed_ids]
    missing = fixed_ids - {c["session"] for c in candidates}
    if missing:
        fail(f"Fixed session not among candidates: {sorted(missing)}", 404, "missing_record")
    if len(fixed_list) > quota:
        fail("Promised sessions already exceed the trial quota", 400, "invalid_input")

    remaining = [c for c in candidates if c["session"] not in fixed_ids]
    need = quota - len(fixed_list)
    if need > len(remaining):
        fail("Quota exceeds the number of available candidate sessions", 400, "invalid_input")

    base_halls, base_pieces = _coverage(fixed_list)

    def key_of(chosen):
        halls, pieces = _coverage(chosen)
        return (len(halls), len(pieces)) if priority == "halls" else (len(pieces), len(halls))

    def describe(combo):
        chosen = fixed_list + list(combo)
        halls, pieces = _coverage(chosen)
        return [c["session"] for c in chosen], sorted(halls), sorted(pieces)

    best = None
    best_key = None
    combo_count = 0
    if need == 0:
        combos = [()]
    else:
        total_combos = 1
        for i in range(need):
            total_combos = total_combos * (len(remaining) - i) // (i + 1)
        if total_combos <= 5000:
            combos = combinations(remaining, need)
        else:
            # Deterministic greedy fallback for large nights.
            chosen_pool = []
            pool = list(remaining)
            current = list(fixed_list)
            for _ in range(need):
                pick = max(pool, key=lambda c: key_of(current + [c]))
                chosen_pool.append(pick)
                pool.remove(pick)
                current.append(pick)
            combos = [tuple(chosen_pool)]

    for combo in combos:
        combo_count += 1
        chosen = fixed_list + list(combo)
        score = key_of(chosen)
        if best_key is None or score > best_key:
            best_key = score
            best = combo

    selected_ids, halls, pieces = describe(best)

    evaluations = []
    for candidate in remaining:
        after_halls = base_halls | {candidate["centre"]}
        after_pieces = base_pieces | {candidate["piece"]}
        adds_hall = len(after_halls) - len(base_halls)
        adds_piece = len(after_pieces) - len(base_pieces)
        evaluations.append({
            "session": candidate["session"],
            "centre": candidate["centre"],
            "piece": candidate["piece"],
            "ordinal": candidate["ordinal"],
            "promised": False,
            "adds_hall": adds_hall,
            "adds_piece": adds_piece,
            "halls_after": len(after_halls),
            "pieces_after": len(after_pieces),
            "admissible": adds_hall + adds_piece >= 1,
            "selected": candidate["session"] in selected_ids,
        })

    # Pareto-frontier alternatives over the one-slot decisions (the story's
    # actual choice): each admissible second session is a distinct coverage
    # trade-off that the duty officer may explicitly overrule the default by.
    pareto = []
    if need == 1:
        for candidate in remaining:
            ids, hh, pp = describe((candidate,))
            pareto.append({"selected": ids, "halls": len(hh), "pieces": len(pp),
                           "halls_covered": hh, "pieces_covered": pp})
        # Keep only nondominated plans under (halls, pieces).
        frontier = []
        for plan in pareto:
            dominated = any(
                other is not plan
                and other["halls"] >= plan["halls"] and other["pieces"] >= plan["pieces"]
                and (other["halls"] > plan["halls"] or other["pieces"] > plan["pieces"])
                for other in pareto
            )
            if not dominated:
                frontier.append(plan)
        pareto = sorted(
            frontier,
            key=lambda p: (-p["halls"], -p["pieces"], p["selected"][-1]),
        )

    return {
        "quota": quota,
        "priority": priority,
        "rule": ("Fill the quota with promised sessions fixed; among the rest choose the "
                 "lexicographic coverage maximum (halls first, then pieces); a candidate "
                 "adding neither a hall nor a piece wastes the slot."),
        "fixed": [{"session": c["session"], "centre": c["centre"], "piece": c["piece"]}
                  for c in fixed_list],
        "selected": selected_ids,
        "halls": len(halls),
        "pieces": len(pieces),
        "halls_covered": halls,
        "pieces_covered": pieces,
        "candidates": evaluations,
        "pareto": pareto,
        "recommended": next((sid for sid in selected_ids if sid not in fixed_ids), None),
        "second_slot": next((sid for sid in selected_ids if sid not in fixed_ids), None),
        "chosen": selected_ids,
        "chosen_sessions": selected_ids,
        "trial_sessions": selected_ids,
        "venue_count": len(halls),
        "centre_count": len(halls),
        "piece_count": len(pieces),
        "venues": halls,
        "centres": halls,
        "repertoires": pieces,
        "enumerated_plans": combo_count,
    }


def plan_allocation(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    inline = _first(body, ("candidates", "items", "choices_catalog"))
    if isinstance(inline, list):
        candidates = inline
        source_night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    else:
        source_night = night
        nrow = get_night(conn, source_night)
        id_filter = _first(body, ("candidate_sessions", "only", "session_filter"))
        if isinstance(id_filter, str):
            id_filter = [part.strip() for part in id_filter.split(",") if part.strip()]
        query = "SELECT * FROM rehearsals WHERE night=?"
        params = [source_night]
        if isinstance(id_filter, list) and id_filter:
            query += f" AND session IN ({','.join('?' for _ in id_filter)})"
            params.extend(str(item) for item in id_filter)
        query += " ORDER BY ordinal, session"
        candidates = [dict(r) for r in rows(conn, query, params)]
        if not candidates:
            fail("No rehearsal candidates on the night list", 404, "missing_record")
    quota = optional_int(body, ("quota", "slots", "trial_quota"), 2, 1, 10000)
    priority = optional_text(body, PRIORITY_KEYS, "halls")
    fixed = _first(body, ("fixed", "fixed_session", "promised_session"))
    plan = select_allocation(candidates, quota=quota, fixed=fixed, priority=priority)
    gray = None
    if inline is None:
        nrow = get_night(conn, source_night)
        gray = nrow["gray_generation"] or nrow["live_generation"]
    plan["night"] = source_night
    plan["default_generation"] = gray or DEFAULT_LIVE_GENERATION
    plan["selections"] = [
        {"session": sid,
         "generation": gray or DEFAULT_LIVE_GENERATION}
        for sid in plan["selected"]
    ]
    return plan


# ---------------------------------------------------------------------------
# 版次粘滞：登记决定 / 开排冻结 / 停发控制
# ---------------------------------------------------------------------------

def _pin_row(conn, row, generation, trial):
    if generation is not None:
        require_ready_generation(conn, generation)
    if row["state"] == "running" and row["generation"] is not None and row["generation"] != generation:
        fail("Version is pinned after rehearsal started; retries must keep it",
             409, "version_pinned")
    if row["promised"] == 1 and row["trial"] == 1 and (not trial or row["generation"] != generation):
        fail("The promised trial session keeps its agreed new-index version",
             409, "promised_locked")
    conn.execute(
        """UPDATE rehearsals
           SET generation=?, trial=?, assigned_at=COALESCE(assigned_at, ?),
               revision=revision+1
           WHERE night=? AND session=?""",
        (generation, 1 if trial else 0, now_text(), row["night"], row["session"]),
    )
    return get_rehearsal(conn, row["night"], row["session"])


def pin_version(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    session = require_text(body, SESSION_KEYS)
    row = get_rehearsal(conn, night, session)
    generation = optional_text(body, GENERATION_KEYS, row["generation"] or DEFAULT_LIVE_GENERATION)
    trial = optional_flag(body, TRIAL_KEYS, True)
    nrow = get_night(conn, night)
    if trial and not (row["trial"] == 1 and row["generation"] == generation):
        if nrow["state"] == "stopped":
            fail("Trial quota issuance has stopped; new sessions use the original index",
                 409, "trial_stopped")
        used = conn.execute(
            "SELECT count(*) AS n FROM rehearsals WHERE night=? AND trial=1", (night,)
        ).fetchone()["n"]
        adding = 0 if row["trial"] == 1 else 1
        if used + adding > nrow["trial_quota"]:
            fail("Trial quota is fully allocated", 409, "quota_exhausted")
    row = _pin_row(conn, row, generation, trial)
    return {**rehearsal_payload(row, nrow), "pinned": True}


def allocate(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    nrow = get_night(conn, night)
    plan_summary = None
    selections = _first(body, ("selections", "assignments", "choices", "allocations"))
    if selections is None and optional_flag(body, ("plan", "apply_plan", "auto_allocate"), False):
        plan_body = {
            key: body[key] for key in
            ("night", "quota", "priority", "fixed", "candidate_sessions", "only")
            if key in body
        }
        plan_summary = plan_allocation(conn, plan_body, role)
        selections = [{"session": sid} for sid in plan_summary["selected"]]
    if not isinstance(selections, list) or not selections:
        fail("Provide selections or set apply_plan=true to use the coverage plan",
             400, "invalid_input")

    default_generation = optional_text(
        body, ("generation", "new_generation", "gray_generation"),
        nrow["gray_generation"] or nrow["live_generation"],
    )
    applied = []
    for item in selections:
        if isinstance(item, str):
            item = {"session": item}
        if not isinstance(item, dict):
            fail("Each selection must be an object", 400, "invalid_input")
        session = require_text(item, SESSION_KEYS)
        generation = optional_text(item, GENERATION_KEYS, default_generation)
        trial = optional_flag(item, TRIAL_KEYS, True)
        row = get_rehearsal(conn, night, session)
        already_same = row["trial"] == 1 and row["generation"] == generation
        if trial and not already_same:
            if nrow["state"] == "stopped":
                fail("Trial quota issuance has stopped for the night", 409, "trial_stopped")
            used = conn.execute(
                "SELECT count(*) AS n FROM rehearsals WHERE night=? AND trial=1", (night,)
            ).fetchone()["n"]
            adding = 0 if row["trial"] == 1 else 1
            if used + adding > nrow["trial_quota"]:
                fail("Trial quota is fully allocated", 409, "quota_exhausted")
        row = _pin_row(conn, row, generation, trial)
        applied.append(rehearsal_payload(row, nrow))

    used = conn.execute(
        "SELECT count(*) AS n FROM rehearsals WHERE night=? AND trial=1", (night,)
    ).fetchone()["n"]
    return {
        "night": night,
        "state": get_night(conn, night)["state"],
        "applied": applied,
        "applied_count": len(applied),
        "trial_used": used,
        "trial_quota": nrow["trial_quota"],
        "trial_remaining": max(0, nrow["trial_quota"] - used),
        "plan": None if plan_summary is None else {
            "selected": plan_summary["selected"],
            "recommended": plan_summary["recommended"],
            "halls": plan_summary["halls"],
            "pieces": plan_summary["pieces"],
            "halls_covered": plan_summary["halls_covered"],
            "pieces_covered": plan_summary["pieces_covered"],
        },
    }


def start_rehearsal(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    session = require_text(body, SESSION_KEYS)
    row = get_rehearsal(conn, night, session)
    nrow = get_night(conn, night)
    if row["state"] == "running":
        # 断线重连后的重试：状态与版次都原样返回，绝不重新分桶/换版。
        return {**rehearsal_payload(row, nrow), "started": True, "retried": True}
    if row["state"] == "finished":
        fail("Rehearsal has already finished", 409, "wrong_state")

    if row["generation"] is None:
        # 未在名额计划中的场次（含停发后新开排的场次）一律用原版。
        conn.execute(
            "UPDATE rehearsals SET generation=?, trial=0, revision=revision+1 "
            "WHERE night=? AND session=?",
            (nrow["live_generation"], night, session),
        )
        row = get_rehearsal(conn, night, session)
    conn.execute(
        "UPDATE rehearsals SET state='running', started_at=COALESCE(started_at,?), "
        "revision=revision+1 WHERE night=? AND session=?",
        (now_text(), night, session),
    )
    row = get_rehearsal(conn, night, session)
    return {**rehearsal_payload(row, nrow), "started": True, "retried": False}


def finish_rehearsal(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    session = require_text(body, SESSION_KEYS)
    row = get_rehearsal(conn, night, session)
    if row["state"] != "finished":
        conn.execute(
            "UPDATE rehearsals SET state='finished', revision=revision+1 "
            "WHERE night=? AND session=?",
            (night, session),
        )
    row = get_rehearsal(conn, night, session)
    return {**rehearsal_payload(row, get_night(conn, night)), "finished": True}


# ---------------------------------------------------------------------------
# 琴谱架按场号查询：场号粘滞路由
# ---------------------------------------------------------------------------

def resolve_session_row(conn, night, session):
    row = conn.execute(
        "SELECT * FROM rehearsals WHERE night=? AND session=?", (night, session)
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM rehearsals WHERE session=? ORDER BY night LIMIT 1", (session,)
        ).fetchone()
    if row is None:
        fail("Rehearsal session is not registered; cannot pin the index version",
             404, "missing_record")
    return row


def session_search(conn, night, session, stand, words):
    row = resolve_session_row(conn, night, session)
    nrow = get_night(conn, row["night"], required=False)
    generation = row["generation"] or (
        nrow["live_generation"] if nrow is not None else DEFAULT_LIVE_GENERATION
    )
    documents = query_generation(conn, generation, words)
    if not words:
        reason = "not_searchable"
    elif documents:
        reason = "matched"
    else:
        reason = "no_current_report"
    return {
        "generation": generation,
        "documents": documents,
        "reason": reason,
        "session": row["session"],
        "night": row["night"],
        "centre": row["centre"],
        "piece": row["piece"],
        "stand": stand,
        "stand_count": row["stands"],
        "rehearsal_state": row["state"],
        "trial": bool(row["trial"]),
        "routed_by": "session_pin",
    }


def search_by_session(conn, body, session_key=None, words=None):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    if session_key is None:
        session_key = require_text(body, SESSION_KEYS)
    if words is None:
        words = tokenize(require_text(body, ("query", "q", "words"), 400))
    stand = optional_text(body, STAND_KEYS, None)
    if stand is None and isinstance(body.get("visitor"), str):
        stand = body["visitor"]
    return session_search(conn, night, session_key, stand, words)


def rehearsal_search(conn, body, role):
    return search_by_session(conn, body)


# ---------------------------------------------------------------------------
# 一晚 120 场 × 4 台琴谱架 × 同样两个词的耗时核验
# ---------------------------------------------------------------------------

def percentile_ms(samples, percent):
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = max(1, (percent * len(ordered) + 99) // 100)
    return ordered[min(rank, len(ordered)) - 1] / 1_000_000


def latency_workload(conn, night=DEFAULT_NIGHT, stands_per_session=None,
                     query="quiet cello", max_sessions=0):
    nrow = get_night(conn, night)
    if stands_per_session is None:
        stands_per_session = nrow["stands_per_session"]
    words = tokenize(query)
    sessions = rows(
        conn,
        "SELECT session FROM rehearsals WHERE night=? ORDER BY ordinal, session",
        (night,),
    )
    if max_sessions and max_sessions > 0:
        sessions = sessions[:max_sessions]
    if not sessions:
        fail("No rehearsals registered for the latency workload", 404, "missing_record")
    samples_ns = []
    for item in sessions:
        for stand_index in range(1, stands_per_session + 1):
            started = perf_counter_ns()
            session_search(
                conn, night, item["session"], f"stand-{stand_index}", words
            )
            samples_ns.append(perf_counter_ns() - started)
    p50 = percentile_ms(samples_ns, 50)
    p95 = percentile_ms(samples_ns, 95)
    maximum = max(samples_ns) / 1_000_000
    return {
        "night": night,
        "query": query,
        "words": words,
        "sessions": len(sessions),
        "stands_per_session": stands_per_session,
        "queries": len(samples_ns),
        "p50_ms": round(p50, 4),
        "p95_ms": round(p95, 4),
        "max_ms": round(maximum, 4),
        "limit_ms": 8.0,
        "within_limit": p95 <= 8.0,
    }


def latency_report(conn, body, role):
    night = optional_text(body, NIGHT_KEYS, DEFAULT_NIGHT)
    query = optional_text(body, ("query", "q", "words"), "quiet cello", 400)
    stands = optional_int(body, ("stands", "stands_per_session"), None, 1, 64)
    max_sessions = optional_int(body, ("sessions", "session_count", "max_sessions"), 0, 0, 100000)
    return latency_workload(
        conn, night=night, stands_per_session=stands, query=query, max_sessions=max_sessions
    )


# ---------------------------------------------------------------------------
# 故事样例装载（四场指定排练 + 当晚其余场次）
# ---------------------------------------------------------------------------

def _ensure_generation(conn, generation, parent):
    """Create a named generation at the parent's cursor when the story loader
    runs against a freshly seeded store that only contains the base index."""
    existing = conn.execute(
        "SELECT state FROM generations WHERE generation=?", (generation,)
    ).fetchone()
    if existing is not None:
        return
    parent_row = conn.execute(
        "SELECT through FROM generations WHERE generation=?", (parent,)
    ).fetchone()
    through = parent_row["through"] if parent_row is not None else 0
    from domain.generation import build_generation
    build_generation(
        conn,
        {"generation": generation, "parent": parent, "through": through},
        "admin",
    )


def load_story(conn, body, role):
    data = json.loads(STORY_FIXTURE.read_text(encoding="utf-8"))
    night = optional_text(body, NIGHT_KEYS, data["night"])
    cfg = data["night_config"]
    _ensure_generation(conn, cfg["gray_generation"], cfg["live_generation"])
    exists = get_night(conn, night, required=False)
    if exists is None:
        conn.execute(
            """INSERT INTO rehearsal_nights
               (night, total_sessions, trial_quota, stands_per_session,
                live_generation, gray_generation)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (night, cfg["total_sessions"], cfg["trial_quota"],
             cfg["stands_per_session"], cfg["live_generation"], cfg["gray_generation"]),
        )
    for item in data["special"]:
        register_one(conn, {**item, "night": night})
    filler = data.get("fillers", {})
    count = filler.get("count", 0)
    centres = filler.get("centres", ["east-hall", "west-hall"])
    pieces = filler.get("pieces", ["送别", "茉莉花"])
    prefix = filler.get("prefix", "R")
    registered_special = len(data["special"])
    for index in range(1, count + 1):
        register_one(conn, {
            "night": night,
            "session": f"{prefix}{index:03d}",
            "centre": centres[index % len(centres)],
            "piece": pieces[index % len(pieces)],
            "ordinal": registered_special + index,
            "stands": cfg["stands_per_session"],
        })
    special_ids = [item["session"] for item in data["special"]]
    plan = plan_allocation(
        conn,
        {"night": night, "quota": data["quota"],
         "priority": data.get("priority", "halls"),
         "candidate_sessions": special_ids},
        role,
    )
    allocation = allocate(
        conn,
        {"night": night, "plan": True, "candidate_sessions": special_ids},
        role,
    )
    return {
        "night": night,
        "special": len(data["special"]),
        "fillers": count,
        "total_registered": registered_special + count,
        "plan": {k: plan[k] for k in ("selected", "recommended", "halls", "pieces",
                                    "halls_covered", "pieces_covered", "pareto")},
        "allocation": {"applied_count": allocation["applied_count"],
                       "trial_used": allocation["trial_used"],
                       "trial_quota": allocation["trial_quota"]},
        "digest": sha256(night.encode()).hexdigest()[:12],
    }
