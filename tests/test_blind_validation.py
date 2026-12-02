"""End-to-end blind validation workflow against the SQLite-backed test app."""
import pytest

from core.passwords import encode_password
from domain.rig_fixtures import rain_sheets
from domain.seed import seed


def _seed_world(client):
    conn = client.raw
    for role in ("admin", "operator", "viewer"):
        conn.execute(
            "INSERT INTO users(username,password,role) VALUES (?,?,?)",
            (role, encode_password(f"{role}-pw"), role),
        )
    from tests.conftest import FakeConn

    seed(FakeConn(conn))
    conn.commit()


def _token(client, username, password):
    resp = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def world(client):
    _seed_world(client)
    tokens = {role: _token(client, role, f"{role}-pw") for role in
              ("admin", "operator", "viewer")}
    return client, tokens


def _fit_tile(client, token, tile_id):
    resp = client.post(f"/tiles/{tile_id}/calibrations", headers=_auth(token))
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job_id"]
    from core.queue_worker import perform_one

    assert perform_one() is True
    resp = client.get(f"/jobs/{job_id}", headers=_auth(token))
    assert resp.json()["status"] == "succeeded", resp.text
    fits = client.get(f"/tiles/{tile_id}/calibrations", headers=_auth(token)).json()["items"]
    return fits[0]["id"]


def test_full_blind_session_flow(world):
    client, tokens = world
    op = _auth(tokens["operator"])
    viewer = _auth(tokens["viewer"])

    tiles = client.get("/tiles", headers=op).json()["items"]
    tile = next(t for t in tiles if t["code"] == "WK-21")
    tile_id = tile["id"]
    calibration_id = _fit_tile(client, tokens["operator"], tile_id)

    # 开场定参评曲线：viewer 无权开场
    resp = client.post(
        "/blind-sessions",
        headers=viewer,
        json={"code": "BLIND-01", "tile_id": tile_id, "calibration_ids": [calibration_id]},
    )
    assert resp.status_code == 403

    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-01", "tile_id": tile_id, "calibration_ids": [calibration_id]},
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]
    assert resp.json()["status"] == "collecting"

    # 同瓦版同时只能开一场盲验
    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-02", "tile_id": tile_id, "calibration_ids": [calibration_id]},
    )
    assert resp.status_code == 409

    # 收卷前没有封存工况
    detail = client.get(f"/blind-sessions/{session_id}", headers=op).json()
    assert detail["conditions"] == []

    # 收卷：封存实测落点；收卷前入账的 30 条工况算本场
    resp = client.post(f"/blind-sessions/{session_id}/seal", headers=op)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "sealed"

    detail = client.get(f"/blind-sessions/{session_id}", headers=op).json()
    in_session = [c for c in detail["conditions"] if c["in_session"]]
    assert len(in_session) == 30
    # 揭晓前实测落点对所有角色保密
    assert all(c["actual_landing_mm"] is None for c in detail["conditions"])

    # 收卷后补录的读数另记，不进本场（补录提交时自动登记为晚到工况）
    late = next(iter(rain_sheets(0))).model_dump()
    late["rig_session"] = "FEB06"
    late["tray_file"] = "wk-1-tray-feb06.csv"
    late["reading_no"] = 1
    late["measured_on"] = late["measured_on"].isoformat()
    resp = client.post(f"/tiles/{tile_id}/rain-trials", headers=op, json=late)
    assert resp.status_code == 201
    # 已收卷的会话不能重复封存
    resp = client.post(f"/blind-sessions/{session_id}/seal", headers=op)
    assert resp.status_code == 409

    detail = client.get(f"/blind-sessions/{session_id}", headers=op).json()
    late_rows = [c for c in detail["conditions"] if not c["in_session"]]
    assert len(late_rows) == 1
    # 晚到工况的实测落点在揭晓前同样保密
    assert late_rows[0]["actual_landing_mm"] is None

    # 各曲线对本场每个工况交预测
    condition_ids = [c["id"] for c in in_session]
    payload = {
        "predictions": [
            {"condition_id": cid, "calibration_id": calibration_id} for cid in condition_ids
        ]
    }
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions", headers=op, json=payload
    )
    assert resp.status_code == 201, resp.text
    accepted = resp.json()["accepted"]
    assert len(accepted) == 30
    # 本演示工况全部落在训练范围内，曲线都算得出
    assert all(item["predicted_landing_mm"] is not None for item in accepted)

    # 重复提交不重复出成绩
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions",
        headers=op,
        json={"predictions": [
            {"condition_id": condition_ids[0], "calibration_id": calibration_id}
        ]},
    )
    assert resp.status_code == 409

    # 未交齐不能揭晓（构造第二场，只交部分预测）
    other_tile = next(t for t in client.get("/tiles", headers=op).json()["items"]
                      if t["code"] == "WK-25")
    other_cal = _fit_tile(client, tokens["operator"], other_tile["id"])
    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-03", "tile_id": other_tile["id"],
              "calibration_ids": [other_cal]},
    )
    second_id = resp.json()["id"]
    client.post(f"/blind-sessions/{second_id}/seal", headers=op)
    second_conditions = client.get(
        f"/blind-sessions/{second_id}", headers=op
    ).json()["conditions"]
    resp = client.post(
        f"/blind-sessions/{second_id}/predictions",
        headers=op,
        json={"predictions": [
            {"condition_id": second_conditions[0]["id"], "calibration_id": other_cal}
        ]},
    )
    assert resp.status_code == 201
    resp = client.post(f"/blind-sessions/{second_id}/reveal", headers=op)
    assert resp.status_code == 409
    assert "must cover every in-session condition" in resp.json()["detail"]

    # 都交完才揭晓
    resp = client.post(f"/blind-sessions/{session_id}/reveal", headers=op)
    assert resp.status_code == 200, resp.text
    outcome = resp.json()
    assert outcome["common_condition_count"] == 30
    metrics = outcome["results"][str(calibration_id)]
    assert metrics["compared_condition_count"] == 30
    assert metrics["mae_mm"] is not None and metrics["mae_mm"] >= 0

    # 揭晓后实测值可见
    detail = client.get(f"/blind-sessions/{session_id}", headers=viewer).json()
    assert all(c["actual_landing_mm"] is not None for c in detail["conditions"]
               if c["in_session"])

    # 同场只揭晓一次；揭晓后再交预测被拒
    resp = client.post(f"/blind-sessions/{session_id}/reveal", headers=op)
    assert resp.status_code == 409
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions",
        headers=op,
        json={"predictions": [
            {"condition_id": condition_ids[0], "calibration_id": calibration_id}
        ]},
    )
    assert resp.status_code == 409


def test_refused_predictions_excluded_from_common_comparison(world):
    """算不出的工况写明原因，且只在各曲线都算得出的工况上比误差。"""
    client, tokens = world
    op = _auth(tokens["operator"])
    tiles = client.get("/tiles", headers=op).json()["items"]
    tile_id = next(t for t in tiles if t["code"] == "WK-21")["id"]
    calibration_id = _fit_tile(client, tokens["operator"], tile_id)

    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-R1", "tile_id": tile_id, "calibration_ids": [calibration_id]},
    )
    session_id = resp.json()["id"]
    client.post(f"/blind-sessions/{session_id}/seal", headers=op)
    conditions = client.get(
        f"/blind-sessions/{session_id}", headers=op
    ).json()["conditions"]

    # 篡改一条封存工况，使其超出曲线训练范围 -> predict_mm 拒绝
    rogue = conditions[0]["id"]
    client.raw.execute(
        "UPDATE blind_conditions SET slope_deg=39.5 WHERE id=?", (rogue,)
    )
    client.raw.commit()

    payload = {"predictions": [
        {"condition_id": c["id"], "calibration_id": calibration_id} for c in conditions
    ]}
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions", headers=op, json=payload
    )
    assert resp.status_code == 201, resp.text
    refused = [a for a in resp.json()["accepted"] if a["error_reason"]]
    assert len(refused) == 1 and "outside the rig calibration range" in refused[0]["error_reason"]

    resp = client.post(f"/blind-sessions/{session_id}/reveal", headers=op)
    assert resp.status_code == 200, resp.text
    metrics = resp.json()["results"][str(calibration_id)]
    # 单曲线时，共同可比工况 = 它算得出的 29 条
    assert resp.json()["common_condition_count"] == 29
    assert metrics["compared_condition_count"] == 29
    assert metrics["refused_condition_count"] == 1


def test_non_competing_calibration_rejected(world):
    client, tokens = world
    op = _auth(tokens["operator"])
    tiles = client.get("/tiles", headers=op).json()["items"]
    tile_21 = next(t for t in tiles if t["code"] == "WK-21")
    tile_25 = next(t for t in tiles if t["code"] == "WK-25")
    cal_21 = _fit_tile(client, tokens["operator"], tile_21["id"])
    cal_25 = _fit_tile(client, tokens["operator"], tile_25["id"])

    # 参评曲线必须属于同一瓦版
    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-X1", "tile_id": tile_21["id"],
              "calibration_ids": [cal_21, cal_25]},
    )
    assert resp.status_code == 409
    assert "same tile revision" in resp.json()["detail"]


def test_predictions_rejected_before_seal(world):
    client, tokens = world
    op = _auth(tokens["operator"])
    tile_id = next(t for t in client.get("/tiles", headers=op).json()["items"]
                   if t["code"] == "WK-21")["id"]
    cal = _fit_tile(client, tokens["operator"], tile_id)
    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-P1", "tile_id": tile_id, "calibration_ids": [cal]},
    )
    session_id = resp.json()["id"]
    # 未收卷时没有封存工况，预测无从挂靠
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions",
        headers=op,
        json={"predictions": [{"condition_id": 1, "calibration_id": cal}]},
    )
    assert resp.status_code == 404


def test_two_curves_common_conditions_only(world):
    """同一瓦版两条曲线：一条对某工况算不出时，只在共同算得出的工况上比误差。"""
    client, tokens = world
    op = _auth(tokens["operator"])
    tile_id = next(t for t in client.get("/tiles", headers=op).json()["items"]
                   if t["code"] == "WK-21")["id"]
    curve_a = _fit_tile(client, tokens["operator"], tile_id)

    # 再产生同一瓦版的第二条曲线（新增读数形成新的样本切点）
    extra = next(iter(rain_sheets(0))).model_dump()
    extra["rig_session"] = "FEB06"
    extra["tray_file"] = "wk-1-tray-feb06.csv"
    extra["reading_no"] = 1
    extra["measured_on"] = extra["measured_on"].isoformat()
    assert client.post(f"/tiles/{tile_id}/rain-trials", headers=op, json=extra).status_code == 201
    curve_b = _fit_tile(client, tokens["operator"], tile_id)
    assert curve_a != curve_b

    resp = client.post(
        "/blind-sessions",
        headers=op,
        json={"code": "BLIND-MULTI", "tile_id": tile_id,
              "calibration_ids": [curve_a, curve_b]},
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["id"]
    client.post(f"/blind-sessions/{session_id}/seal", headers=op)
    conditions = client.get(
        f"/blind-sessions/{session_id}", headers=op
    ).json()["conditions"]
    in_session = [c for c in conditions if c["in_session"]]
    assert len(in_session) == 31

    # 让曲线 B 对其中一个工况算不出（超出其训练范围）
    rogue = in_session[0]["id"]
    client.raw.execute(
        "UPDATE blind_conditions SET slope_deg=39.5 WHERE id=?", (rogue,)
    )
    client.raw.commit()

    payload = {"predictions": []}
    for cid in (curve_a, curve_b):
        payload["predictions"].extend(
            {"condition_id": c["id"], "calibration_id": cid} for c in in_session
        )
    resp = client.post(
        f"/blind-sessions/{session_id}/predictions", headers=op, json=payload
    )
    assert resp.status_code == 201, resp.text
    refused_b = [a for a in resp.json()["accepted"]
                 if a["calibration_id"] == curve_b and a["error_reason"]]
    assert len(refused_b) == 1
    refused_a = [a for a in resp.json()["accepted"]
                 if a["calibration_id"] == curve_a and a["error_reason"]]
    assert len(refused_a) == 1  # 同一工况对两条曲线都超范围

    resp = client.post(f"/blind-sessions/{session_id}/reveal", headers=op)
    assert resp.status_code == 200, resp.text
    outcome = resp.json()
    # 共同算得出的工况 = 31 - 1 = 30
    assert outcome["common_condition_count"] == 30
    for cid in (curve_a, curve_b):
        metrics = outcome["results"][str(cid)]
        assert metrics["compared_condition_count"] == 30
        assert metrics["refused_condition_count"] == 1
        assert metrics["mae_mm"] is not None
