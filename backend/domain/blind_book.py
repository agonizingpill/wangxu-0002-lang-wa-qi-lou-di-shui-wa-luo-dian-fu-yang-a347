"""Blind validation ledger: seal rig outcomes, collect curve predictions, reveal once."""
import math
from statistics import mean

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.calibrations import calibration
from domain.drip_curve import predict_mm
from domain.rig_book import tile

SESSION_SELECT = "SELECT * FROM blind_sessions WHERE id=%s"


def session(conn, session_id, *, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    row = conn.execute(SESSION_SELECT + lock_clause, (session_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Blind session not found")
    return row


def list_sessions(conn, offset, limit):
    return conn.execute(
        """
        SELECT s.*, t.code AS tile_code, t.revision AS tile_revision,
               (SELECT count(*) FROM blind_conditions c WHERE c.session_id=s.id AND c.in_session)
                   AS in_session_condition_count,
               (SELECT count(*) FROM blind_conditions c WHERE c.session_id=s.id AND NOT c.in_session)
                   AS late_condition_count
        FROM blind_sessions s JOIN tile_profiles t ON t.id=s.tile_id
        ORDER BY s.id DESC OFFSET %s LIMIT %s
        """,
        (offset, limit),
    ).fetchall()


def create_session(conn, form, user_id):
    tile(conn, form.tile_id, lock=True)
    duplicate = conn.execute(
        "SELECT 1 FROM blind_sessions WHERE code=%s", (form.code,)
    ).fetchone()
    if duplicate:
        raise DomainError(409, "Blind session code already exists")
    open_session = conn.execute(
        """
        SELECT 1 FROM blind_sessions
        WHERE tile_id=%s AND status IN ('collecting', 'sealed')
        """,
        (form.tile_id,),
    ).fetchone()
    if open_session:
        raise DomainError(409, "This tile revision already has an open blind session")

    calibration_ids = list(dict.fromkeys(form.calibration_ids))
    for calibration_id in calibration_ids:
        selected = calibration(conn, calibration_id)
        if selected["tile_id"] != form.tile_id:
            raise DomainError(409, "Every competing curve must belong to the same tile revision")
        if selected["job_status"] != "succeeded" or selected["model"] is None:
            raise DomainError(409, "Every competing curve must be a completed calibration")
    row = conn.execute(
        """
        INSERT INTO blind_sessions(code, tile_id, calibration_ids, created_by)
        VALUES (%s, %s, %s, %s) RETURNING *
        """,
        (form.code, form.tile_id, Jsonb(calibration_ids), user_id),
    ).fetchone()
    return row


def _materialize_conditions(conn, session_id, tile_id, cutoff_trial_id):
    """Snapshot this tile's rig readings; rows past the cutoff are late and excluded."""
    conn.execute(
        """
        INSERT INTO blind_conditions
            (session_id, trial_id, in_session, slope_deg, rain_mm_h,
             crosswind_m_s, actual_landing_mm)
        SELECT %s, r.id, r.id <= %s, r.slope_deg, r.rain_mm_h,
               r.crosswind_m_s, r.landing_mm
        FROM rain_trials r
        WHERE r.tile_id=%s
        ON CONFLICT (session_id, trial_id) DO NOTHING
        """,
        (session_id, cutoff_trial_id, tile_id),
    )


def register_late_readings(conn, tile_id):
    """收卷后补录的读数自动另记为晚到工况，不参与本场盲验。"""
    open_rows = conn.execute(
        "SELECT id, cutoff_trial_id FROM blind_sessions "
        "WHERE tile_id=%s AND status IN ('sealed', 'revealed')",
        (tile_id,),
    ).fetchall()
    for row in open_rows:
        _materialize_conditions(conn, row["id"], tile_id, row["cutoff_trial_id"])


def seal_session(conn, session_id):
    """收卷：封存实测落点，收卷前入账的工况算本场，后到的另记。"""
    selected = session(conn, session_id, lock=True)
    if selected["status"] != "collecting":
        raise DomainError(409, "Only a collecting blind session can be sealed")
    cutoff = conn.execute(
        "SELECT max(id) AS cutoff FROM rain_trials WHERE tile_id=%s",
        (selected["tile_id"],),
    ).fetchone()["cutoff"]
    if cutoff is None:
        raise DomainError(409, "The tile revision has no rig readings to seal")

    conn.execute(
        """
        UPDATE blind_sessions
        SET status='sealed', cutoff_trial_id=%s, sealed_at=now()
        WHERE id=%s
        """,
        (cutoff, session_id),
    )
    _materialize_conditions(conn, session_id, selected["tile_id"], cutoff)
    return session(conn, session_id)


def _eligible_condition(conn, session_row, condition_id, lock=False):
    lock_clause = " FOR UPDATE" if lock else ""
    condition = conn.execute(
        "SELECT * FROM blind_conditions WHERE id=%s" + lock_clause, (condition_id,)
    ).fetchone()
    if condition is None or condition["session_id"] != session_row["id"]:
        raise DomainError(404, "Blind condition not found in this session")
    if not condition["in_session"]:
        raise DomainError(409, "Late readings are recorded separately and take no part in the trial")
    return condition


def submit_predictions(conn, session_id, items, user_id):
    """各曲线交齐预测；算不出的工况写明原因；揭晓前后均不重复出成绩。"""
    selected = session(conn, session_id, lock=True)
    if selected["status"] == "revealed":
        raise DomainError(409, "The blind session has already been revealed")

    models = {}
    accepted = []
    for item in items:
        if item.calibration_id not in selected["calibration_ids"]:
            raise DomainError(409, "This calibration is not among the competing curves")
        condition = _eligible_condition(conn, selected, item.condition_id, lock=True)
        if item.calibration_id not in models:
            models[item.calibration_id] = calibration(conn, item.calibration_id)["model"]
        try:
            predicted = predict_mm(models[item.calibration_id], condition)
            reason = None
        except DomainError as exc:
            predicted = None
            reason = exc.detail
        result = conn.execute(
            """
            INSERT INTO blind_predictions
                (condition_id, calibration_id, predicted_landing_mm, error_reason, submitted_by)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (condition_id, calibration_id) DO NOTHING
            RETURNING id
            """,
            (condition["id"], item.calibration_id, predicted, reason, user_id),
        )
        saved = result.fetchone()
        if saved is None or result.rowcount == 0:
            raise DomainError(409, "This curve already submitted a result for the condition")
        accepted.append(
            {
                "condition_id": condition["id"],
                "calibration_id": item.calibration_id,
                "predicted_landing_mm": predicted,
                "error_reason": reason,
            }
        )
    return {"session_id": session_id, "accepted": accepted}


def prediction_coverage(conn, session_row):
    return conn.execute(
        """
        SELECT p.calibration_id,
               count(*) FILTER (WHERE p.predicted_landing_mm IS NOT NULL) AS computed,
               count(*) FILTER (WHERE p.error_reason IS NOT NULL) AS refused,
               count(*) AS submitted,
               (SELECT count(*) FROM blind_conditions c
                 WHERE c.session_id=%s AND c.in_session) AS total
        FROM blind_predictions p
        JOIN blind_conditions c ON c.id=p.condition_id
        WHERE c.session_id=%s AND c.in_session
        GROUP BY p.calibration_id ORDER BY p.calibration_id
        """,
        (session_row["id"], session_row["id"]),
    ).fetchall()


def reveal_session(conn, session_id):
    """都交完才揭晓；在各曲线都算得出的工况上比误差；同场只开一次盲验。"""
    selected = session(conn, session_id, lock=True)
    if selected["status"] == "revealed":
        raise DomainError(409, "The blind session has already been revealed")
    if selected["status"] != "sealed":
        raise DomainError(409, "Seal the rig readings before revealing the results")

    in_session_total = conn.execute(
        "SELECT count(*) AS n FROM blind_conditions WHERE session_id=%s AND in_session",
        (session_id,),
    ).fetchone()["n"]
    if in_session_total == 0:
        raise DomainError(409, "No in-session conditions were sealed")

    coverage = prediction_coverage(conn, selected)
    missing = [
        str(calibration_id)
        for calibration_id in selected["calibration_ids"]
        if not any(row["calibration_id"] == calibration_id and row["submitted"] == in_session_total
                   for row in coverage)
    ]
    if missing:
        raise DomainError(
            409, "Every competing curve must cover every in-session condition first; missing: "
            + ", ".join(missing)
        )

    common = conn.execute(
        """
        SELECT c.id AS condition_id, c.slope_deg, c.rain_mm_h, c.crosswind_m_s,
               c.actual_landing_mm,
               p.calibration_id, p.predicted_landing_mm
        FROM blind_conditions c
        JOIN blind_predictions p ON p.condition_id=c.id
        WHERE c.session_id=%s AND c.in_session AND p.predicted_landing_mm IS NOT NULL
        ORDER BY c.id, p.calibration_id
        """,
        (session_id,),
    ).fetchall()
    per_curve = {}
    for row in common:
        per_curve.setdefault(row["calibration_id"], set()).add(row["condition_id"])
    common_ids = None
    for condition_ids in per_curve.values():
        common_ids = condition_ids if common_ids is None else common_ids & condition_ids
    common_ids = common_ids or set()

    results = {}
    for calibration_id in selected["calibration_ids"]:
        rows = [row for row in common
                if row["calibration_id"] == calibration_id and row["condition_id"] in common_ids]
        errors = sorted(
            abs(row["actual_landing_mm"] - row["predicted_landing_mm"]) for row in rows
        )
        if errors:
            mae = round(mean(errors), 2)
            # 与 drip_curve 留出误差一致的 nearest-rank P90 口径
            p90 = errors[math.ceil(0.9 * len(errors)) - 1]
        else:
            mae = None
            p90 = None
        refused = next(
            (row["refused"] for row in coverage if row["calibration_id"] == calibration_id), 0
        )
        results[str(calibration_id)] = {
            "compared_condition_count": len(errors),
            "refused_condition_count": refused,
            "mae_mm": mae,
            "p90_absolute_error_mm": round(p90, 2) if p90 is not None else None,
        }

    conn.execute(
        "UPDATE blind_sessions SET status='revealed', revealed_at=now() WHERE id=%s",
        (session_id,),
    )
    return {
        "session_id": session_id,
        "common_condition_count": len(common_ids),
        "in_session_condition_count": in_session_total,
        "results": results,
    }


def detail(conn, session_id):
    selected = session(conn, session_id)
    rows = conn.execute(
        "SELECT * FROM blind_conditions WHERE session_id=%s ORDER BY id",
        (session_id,),
    ).fetchall()
    predictions = conn.execute(
        """
        SELECT p.* FROM blind_predictions p
        JOIN blind_conditions c ON c.id=p.condition_id
        WHERE c.session_id=%s ORDER BY p.id
        """,
        (session_id,),
    ).fetchall()
    # 揭晓前实测落点对所有角色保密
    for row in rows:
        if selected["status"] != "revealed":
            row["actual_landing_mm"] = None
    return {
        "session": selected,
        "conditions": rows,
        "predictions": predictions,
        "coverage": prediction_coverage(conn, selected),
    }
