"""维修工单批量验收的规则测试（FastAPI TestClient + 真实 SQLite）。

覆盖任务要求的关键语义：
- 一轮 = 开门记录紧接关门记录，两条都在时段内（含两端）；
- 记录排序：先看实际时刻，同刻按登记顺序；
- 时段重叠的整批：能配齐就验收，每条记录只用一次；
- 配不齐 / 批内单号重复 / 单号已验收 -> 整批退回，不占用任何记录；
- 两批争用：先验收的批次占用记录，后批只能配剩余记录；
- 补登后：已存凭据不变，被占用记录仍不可复用，新补登记录可配新单；
- 凭单号查验收当时用到的开关门记录。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

BASE = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)


def ts(minutes: float = 0, seconds: float = 0, micro: int = 0) -> str:
    """固定基准时刻（安全的过去时间）+ 偏移，返回 ISO-8601。"""
    t = BASE + timedelta(minutes=minutes, seconds=seconds, microseconds=micro)
    return t.isoformat()


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "pytest-accept.db"), seed=False)
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ 辅助

def add_hall(c: TestClient, code: str) -> dict:
    r = c.post("/api/halls", json={"code": code, "name": f"展厅{code}"})
    assert r.status_code == 201, r.text
    return r.json()


def add_door(c: TestClient, code: str, a: str, b: str) -> dict:
    r = c.post("/api/doors", json={"code": code, "hall_a_code": a, "hall_b_code": b})
    assert r.status_code == 201, r.text
    return r.json()


def door_event(c: TestClient, door: str, action: str, when: str) -> dict:
    r = c.post(
        "/api/door-events",
        json={"door_code": door, "action": action, "occurred_at": when},
    )
    assert r.status_code == 201, r.text
    return r.json()["door_event"]


def make_door(c: TestClient, tag: str) -> str:
    """建一对展厅 + 一扇门，返回门编码。"""
    add_hall(c, f"H{tag}A")
    add_hall(c, f"H{tag}B")
    add_door(c, f"D{tag}", f"H{tag}A", f"H{tag}B")
    return f"D{tag}"


def add_round(c: TestClient, door: str, open_min: float, close_min: float) -> tuple[dict, dict]:
    """登记一对开/关门记录，返回 (open_event, close_event)。"""
    o = door_event(c, door, "open", ts(open_min))
    cl = door_event(c, door, "close", ts(close_min))
    return o, cl


def accept(c: TestClient, orders: list[dict], **extra):
    return c.post("/api/acceptances", json={"orders": orders, **extra})


def order(order_no: str, door: str, start_min: float, end_min: float, k: int) -> dict:
    return {
        "order_no": order_no,
        "door_code": door,
        "window_start": ts(start_min),
        "window_end": ts(end_min),
        "rounds_required": k,
    }


def accepted_order(c: TestClient, order_no: str) -> dict:
    r = c.get(f"/api/acceptances/{order_no}")
    assert r.status_code == 200, r.text
    return r.json()


def used_event_ids(view: dict) -> list[int]:
    ids: list[int] = []
    for rnd in view["rounds"]:
        ids.append(rnd["open_event"]["id"])
        ids.append(rnd["close_event"]["id"])
    return ids


# ------------------------------------------------------------------ 基本验收与凭据查询

def test_single_order_accept_and_credential_query(client: TestClient):
    door = make_door(client, "S1")
    o1, c1 = add_round(client, door, 0, 2)     # 轮次1: 10:00-10:02
    o2, c2 = add_round(client, door, 10, 12)   # 轮次2: 10:10-10:12

    r = accept(client, [order("WO-S1", door, -5, 15, 2)], actor="领班-老赵")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["accepted"] is True and body["order_count"] == 1
    view = body["orders"][0]
    assert view["order_no"] == "WO-S1"
    assert view["rounds_required"] == 2 and view["rounds_assigned"] == 2
    # 配到的就是登记的两轮（按时刻升序）
    assert [rnd["open_event"]["id"] for rnd in view["rounds"]] == [o1["id"], o2["id"]]
    assert [rnd["close_event"]["id"] for rnd in view["rounds"]] == [c1["id"], c2["id"]]
    assert [rnd["round_no"] for rnd in view["rounds"]] == [1, 2]

    # 凭单号查询：验收当时用到的开关门记录
    got = accepted_order(client, "WO-S1")
    assert used_event_ids(got) == [o1["id"], c1["id"], o2["id"], c2["id"]]
    assert got["rounds"][0]["open_event"]["occurred_at"].startswith("2026-11-30T10:00:00")
    assert got["actor"] == "领班-老赵"
    # 列表接口也能看到
    assert [o["order_no"] for o in client.get("/api/acceptances").json()] == ["WO-S1"]
    # 未验收单号 -> 404
    assert client.get("/api/acceptances/WO-NOPE").status_code == 404


def test_round_requires_open_immediately_followed_by_close(client: TestClient):
    door = make_door(client, "P1")
    # open, open, close：只有后一对构成一轮
    door_event(client, door, "open", ts(0))
    o2 = door_event(client, door, "open", ts(1))
    c2 = door_event(client, door, "close", ts(2))

    # 需要 2 轮 -> 配不齐，整批退回
    r = accept(client, [order("WO-P1", door, -1, 5, 2)])
    assert r.status_code == 409, r.text
    assert "配不齐" in r.json()["detail"]
    assert client.get("/api/acceptances").json() == []

    # 需要 1 轮 -> 验收，配到的是 (open@10:01, close@10:02)
    r = accept(client, [order("WO-P1", door, -1, 5, 1)])
    assert r.status_code == 201, r.text
    view = r.json()["orders"][0]
    assert used_event_ids(view) == [o2["id"], c2["id"]]

    # 另一条门：孤零零的 close / open 都不构成轮次
    door2 = make_door(client, "P2")
    door_event(client, door2, "close", ts(0))
    door_event(client, door2, "open", ts(1))
    r = accept(client, [order("WO-P2", door2, -1, 5, 1)])
    assert r.status_code == 409
    short = r.json()["details"]["shortage"][0]
    assert short["rounds_available_in_window"] == 0


def test_window_bounds_inclusive(client: TestClient):
    door = make_door(client, "W1")
    # 开/关恰好压在时段两端 -> 算一轮
    o1, c1 = add_round(client, door, 0, 10)
    r = accept(client, [order("WO-W1", door, 0, 10, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [o1["id"], c1["id"]]

    door2 = make_door(client, "W2")
    # 开门比时段起点早 1 微秒 -> 不算
    door_event(client, door2, "open", (BASE + timedelta(microseconds=-1)).isoformat())
    door_event(client, door2, "close", ts(5))
    r = accept(client, [order("WO-W2", door2, 0, 10, 1)])
    assert r.status_code == 409

    door3 = make_door(client, "W3")
    # 关门比时段终点晚 1 微秒 -> 不算
    door_event(client, door3, "open", ts(5))
    door_event(client, door3, "close",
               (BASE + timedelta(minutes=10, microseconds=1)).isoformat())
    r = accept(client, [order("WO-W3", door3, 0, 10, 1)])
    assert r.status_code == 409


def test_same_timestamp_pairing_uses_registration_order(client: TestClient):
    # 同一实际时刻：先登记 open 后登记 close -> 构成一轮
    door = make_door(client, "T1")
    o1 = door_event(client, door, "open", ts(0))
    c1 = door_event(client, door, "close", ts(0))
    r = accept(client, [order("WO-T1", door, 0, 0, 1)])  # 时段起止同一刻（含两端）
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [o1["id"], c1["id"]]

    # 同一实际时刻：先登记 close 后登记 open -> 序列是 close,open，不构成一轮
    door2 = make_door(client, "T2")
    door_event(client, door2, "close", ts(0))
    door_event(client, door2, "open", ts(0))
    r = accept(client, [order("WO-T2", door2, 0, 0, 1)])
    assert r.status_code == 409


# ------------------------------------------------------------------ 时段重叠与整批原子

def test_overlapping_windows_batch_accepted(client: TestClient):
    """同一批两张单时段重叠：整批能配齐就验收，各自拿到不同记录。"""
    door = make_door(client, "O1")
    add_round(client, door, 0, 2)    # R1
    r2 = add_round(client, door, 10, 12)   # R2
    r3 = add_round(client, door, 20, 22)   # R3
    r4 = add_round(client, door, 30, 32)   # R4

    # A1 的窗口覆盖 R2/R3，A2 的窗口覆盖 R3/R4，两窗重叠 [10:15,10:25]
    r = accept(client, [
        order("WO-O1", door, 5, 25, 1),
        order("WO-O2", door, 15, 35, 2),
    ])
    assert r.status_code == 201, r.text
    a1, a2 = r.json()["orders"]
    # 确定性分配：A1 拿 R2，A2 拿 R3+R4（A2 窗口截止更晚但只能用 R3 之后的）
    assert used_event_ids(a1) == [r2[0]["id"], r2[1]["id"]]
    assert used_event_ids(a2) == [r3[0]["id"], r3[1]["id"], r4[0]["id"], r4[1]["id"]]
    # 每条记录只用一次：两单凭据无交集
    assert not (set(used_event_ids(a1)) & set(used_event_ids(a2)))


def test_allocation_prefers_tightest_window(client: TestClient):
    """ greedy 不能把公共轮次分给窗口更宽的单：窗口紧的单优先。"""
    door = make_door(client, "G1")
    r1 = add_round(client, door, 0, 2)    # R1: 10:00-10:02
    r2 = add_round(client, door, 10, 12)  # R2: 10:10-10:12

    # 宽窗口单报单在前：若按报单顺序先到先得，宽单会拿走 R1，窄单配不齐；
    # 最优分配应让窄单拿 R1、宽单拿 R2，整批验收。
    r = accept(client, [
        order("WO-WIDE", door, -5, 15, 1),   # 可用 R1/R2
        order("WO-TIGHT", door, -5, 5, 1),   # 只能用 R1
    ])
    assert r.status_code == 201, r.text
    wide, tight = r.json()["orders"]
    assert used_event_ids(tight) == [r1[0]["id"], r1[1]["id"]]
    assert used_event_ids(wide) == [r2[0]["id"], r2[1]["id"]]


def test_shortage_rejects_whole_batch_and_consumes_nothing(client: TestClient):
    door = make_door(client, "R1")
    add_round(client, door, 0, 2)   # 只有 1 轮

    # 批内一张能配齐、一张配不齐 -> 整批退回
    r = accept(client, [
        order("WO-R1-OK", door, -5, 5, 1),
        order("WO-R1-SHORT", door, -5, 5, 1),
    ])
    assert r.status_code == 409, r.text
    assert "整批退回" in r.json()["detail"]
    assert client.get("/api/acceptances").json() == []  # 一行不写

    # 不占用任何记录：随后单独验收能配齐的单，仍用得上那对记录
    r = accept(client, [order("WO-R1-OK", door, -5, 5, 1)])
    assert r.status_code == 201, r.text
    assert client.get("/api/acceptances/WO-R1-SHORT").status_code == 404


def test_duplicate_order_no_in_batch_rejected(client: TestClient):
    door = make_door(client, "DUP")
    add_round(client, door, 0, 2)
    add_round(client, door, 10, 12)
    r = accept(client, [
        order("WO-DUP", door, -5, 5, 1),
        order("WO-DUP", door, 5, 15, 1),
    ])
    assert r.status_code == 409, r.text
    assert "批内工单号重复" in r.json()["detail"]
    assert r.json()["details"]["duplicates_in_batch"] == ["WO-DUP"]
    assert client.get("/api/acceptances").json() == []


def test_already_accepted_order_no_rejected(client: TestClient):
    door = make_door(client, "EX1")
    add_round(client, door, 0, 2)
    add_round(client, door, 10, 12)
    assert accept(client, [order("WO-EX", door, -5, 5, 1)]).status_code == 201

    # 同一单号再次报验（哪怕换门换窗）-> 整批退回
    r = accept(client, [order("WO-EX", door, 5, 15, 1)])
    assert r.status_code == 409, r.text
    assert "已验收" in r.json()["detail"]
    assert r.json()["details"]["already_accepted"] == ["WO-EX"]
    # 原单凭据不受影响
    assert len(accepted_order(client, "WO-EX")["rounds"]) == 1


# ------------------------------------------------------------------ 两批争用

def test_two_batches_contend_records(client: TestClient):
    door = make_door(client, "C1")
    r1 = add_round(client, door, 0, 2)
    r2 = add_round(client, door, 10, 12)

    # 第一批验收 1 轮（拿最早的 R1）
    r = accept(client, [order("WO-C1", door, -5, 15, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [r1[0]["id"], r1[1]["id"]]

    # 第二批时段重叠、要 2 轮 -> 只剩 1 轮可用，整批退回
    r = accept(client, [order("WO-C2", door, -5, 15, 2)])
    assert r.status_code == 409, r.text
    short = r.json()["details"]["shortage"][0]
    assert short["rounds_required"] == 2 and short["rounds_available_in_window"] == 1
    assert client.get("/api/acceptances/WO-C2").status_code == 404

    # 第二批改要 1 轮 -> 用剩余的 R2 验收；第一批凭据不变
    r = accept(client, [order("WO-C2", door, -5, 15, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [r2[0]["id"], r2[1]["id"]]
    assert used_event_ids(accepted_order(client, "WO-C1")) == [r1[0]["id"], r1[1]["id"]]


# ------------------------------------------------------------------ 补登之后

def test_backfill_after_acceptance_keeps_credential_and_single_use(client: TestClient):
    door = make_door(client, "BF")
    o1, c1 = add_round(client, door, 0, 10)   # 一轮：10:00 开、10:10 关

    # 验收 WO-BF，占用 (o1, c1)
    r = accept(client, [order("WO-BF", door, -5, 15, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [o1["id"], c1["id"]]

    # 补登一条 10:05 的关门（落在 o1 与 c1 之间）：o1 的“紧接”对象变成新记录
    r = client.post("/api/door-events/backfill", json={
        "door_code": door, "action": "close", "occurred_at": ts(5),
        "note": "漏报关门补登",
    })
    assert r.status_code == 201, r.text
    bf_close = r.json()["door_event"]
    assert bf_close["source"] == "backfill"

    # 凭据查询：WO-BF 的凭据仍是验收当时的 (o1, c1)，补登不改单
    view = accepted_order(client, "WO-BF")
    assert used_event_ids(view) == [o1["id"], c1["id"]]
    assert "credential_note" in view

    # 每条记录只能用一次：虽然补登给 o1 配上了新的关门记录，
    # (o1, bf_close) 含已占用的 o1 -> 不可再用；c1 落单 -> 新单配不齐
    r = accept(client, [order("WO-BF2", door, -5, 15, 1)])
    assert r.status_code == 409, r.text
    assert client.get("/api/acceptances/WO-BF2").status_code == 404

    # 补登一对全新的开/关 -> 新单可以用新记录验收（门岗上报照常入账）
    r = client.post("/api/door-events/backfill", json={
        "door_code": door, "action": "open", "occurred_at": ts(20),
    })
    assert r.status_code == 201, r.text
    o2 = r.json()["door_event"]
    r = client.post("/api/door-events/backfill", json={
        "door_code": door, "action": "close", "occurred_at": ts(22),
    })
    assert r.status_code == 201, r.text
    c2 = r.json()["door_event"]

    r = accept(client, [order("WO-BF3", door, 18, 25, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [o2["id"], c2["id"]]
    # 老单凭据依旧
    assert used_event_ids(accepted_order(client, "WO-BF")) == [o1["id"], c1["id"]]


def test_live_events_still_recorded_during_acceptance(client: TestClient):
    """验收前后门岗实时上报照常入账，并可供后续批次配轮。"""
    door = make_door(client, "LV")
    o1, c1 = add_round(client, door, 0, 2)
    assert accept(client, [order("WO-LV1", door, -5, 5, 1)]).status_code == 201

    # 门岗继续上报一对新记录（实时登记）
    o2 = door_event(client, door, "open", ts(10))
    c2 = door_event(client, door, "close", ts(12))
    events = client.get("/api/door-events").json()
    assert [e["id"] for e in events if e["door_code"] == door] == [
        o1["id"], c1["id"], o2["id"], c2["id"],
    ]

    # 新记录可用于下一批验收
    r = accept(client, [order("WO-LV2", door, 5, 15, 1)])
    assert r.status_code == 201, r.text
    assert used_event_ids(r.json()["orders"][0]) == [o2["id"], c2["id"]]


# ------------------------------------------------------------------ 校验与重置

def test_acceptance_validation_errors(client: TestClient):
    door = make_door(client, "V1")
    add_round(client, door, 0, 2)

    # 未知门编码 -> 404
    r = accept(client, [order("WO-V1", "NOPE", -5, 5, 1)])
    assert r.status_code == 404
    # 时段起 > 止 -> 422
    r = accept(client, [{
        "order_no": "WO-V2", "door_code": door,
        "window_start": ts(5), "window_end": ts(0), "rounds_required": 1,
    }])
    assert r.status_code == 422
    # 所需轮数 < 1 -> 422
    r = accept(client, [order("WO-V3", door, -5, 5, 0)])
    assert r.status_code == 422
    # 空批 -> 422
    assert accept(client, []).status_code == 422
    # 单号含非法字符 -> 422
    r = accept(client, [{
        "order_no": "WO 带空格", "door_code": door,
        "window_start": ts(-5), "window_end": ts(5), "rounds_required": 1,
    }])
    assert r.status_code == 422
    assert client.get("/api/acceptances").json() == []


def test_reset_clears_acceptances(client: TestClient):
    door = make_door(client, "Z1")
    add_round(client, door, 0, 2)
    assert accept(client, [order("WO-Z1", door, -5, 5, 1)]).status_code == 201
    assert len(client.get("/api/acceptances").json()) == 1

    # 制造一条已生效补登（door_events 与 backfills 存在循环外键，
    # 重置必须能处理这种数据形态）
    r = client.post("/api/door-events/backfill", json={
        "door_code": door, "action": "open", "occurred_at": ts(10),
    })
    assert r.status_code == 201, r.text

    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200, r.text
    assert client.get("/api/acceptances").json() == []
    assert client.get("/api/acceptances/WO-Z1").status_code == 404
    # 重置后门记录也清空，可重新走完整流程
    assert client.get("/api/door-events").json() == []
    assert client.get("/api/backfills").json() == []
