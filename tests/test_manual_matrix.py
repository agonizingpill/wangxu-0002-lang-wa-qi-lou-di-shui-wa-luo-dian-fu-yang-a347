"""HTTP status/role matrix for the blind validation API."""
import pytest

from tests.test_blind_validation import _auth, _fit_tile, _seed_world, _token


@pytest.fixture()
def world(client):
    _seed_world(client)
    tokens = {role: _token(client, role, f"{role}-pw")
              for role in ("admin", "operator", "viewer")}
    return client, tokens


def test_http_status_matrix(world):
    client, tokens = world
    op = _auth(tokens["operator"])
    admin = _auth(tokens["admin"])
    viewer = _auth(tokens["viewer"])
    tile_id = next(t for t in client.get("/tiles", headers=op).json()["items"]
                   if t["code"] == "WK-21")["id"]
    cal = _fit_tile(client, tokens["operator"], tile_id)

    def code(method, url, **kw):
        return getattr(client, method)(url, **kw).status_code

    # 角色：viewer 不能开场；但能读列表
    assert code("post", "/blind-sessions", headers=viewer,
                json={"code": "RB", "tile_id": tile_id, "calibration_ids": [cal]}) == 403
    assert code("get", "/blind-sessions", headers=viewer) == 200
    # 未知会话与坏契约
    assert code("get", "/blind-sessions/9999", headers=op) == 404
    assert code("post", "/blind-sessions/9999/seal", headers=op) == 404
    assert code("post", "/blind-sessions", headers=op, json={"code": "RB"}) == 422
    assert code("post", "/blind-sessions", headers=op,
                json={"code": "RB", "tile_id": tile_id, "calibration_ids": [999]}) == 404

    r = client.post("/blind-sessions", headers=op,
                    json={"code": "RB", "tile_id": tile_id, "calibration_ids": [cal]})
    assert r.status_code == 201
    sid = r.json()["id"]
    # collecting 阶段不能揭晓；admin 可读
    assert code("post", f"/blind-sessions/{sid}/reveal", headers=op) == 409
    assert code("get", f"/blind-sessions/{sid}", headers=admin) == 200
    # 收卷与重复收卷
    assert code("post", f"/blind-sessions/{sid}/seal", headers=op) == 200
    assert code("post", f"/blind-sessions/{sid}/seal", headers=op) == 409
    # 非参评曲线（含不存在的 id）提交预测 -> 先被参评名单拦下，返回 409，不泄露校准是否存在
    conds = client.get(f"/blind-sessions/{sid}", headers=op).json()["conditions"]
    assert code("post", f"/blind-sessions/{sid}/predictions", headers=op,
                json={"predictions": [
                    {"condition_id": conds[0]["id"], "calibration_id": 999}
                ]}) == 409
