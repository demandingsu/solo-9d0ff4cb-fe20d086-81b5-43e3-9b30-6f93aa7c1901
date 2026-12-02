"""用例层：在 SQLite 连接上完成登记与补登，包含业务校验。

路由只负责 HTTP 编解码；所有规则在这里和 ``adjudication`` 中落地。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import db as dbmod
from .acceptance import allocate_door_rounds, find_candidate_rounds
from .timeutil import iso_from_us, now_iso, now_us, to_us


class ApiError(Exception):
    """携带 HTTP 状态码与可读信息的业务错误。"""

    def __init__(self, status_code: int, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


# ---------------------------------------------------------------- 基础数据

def create_hall(conn: sqlite3.Connection, code: str, name: str) -> dict[str, Any]:
    try:
        cur = conn.execute(
            "INSERT INTO halls(code, name, created_at) VALUES (?, ?, ?)",
            (code, name, now_iso()),
        )
    except sqlite3.IntegrityError as exc:
        raise ApiError(409, f"展厅编码已存在：{code}") from exc
    conn.commit()
    return get_hall(conn, int(cur.lastrowid))


def get_hall(conn: sqlite3.Connection, hall_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM halls WHERE id = ?", (hall_id,)).fetchone()
    if row is None:
        raise ApiError(404, f"展厅不存在：id={hall_id}")
    return dict(row)


def get_hall_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM halls WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, f"展厅编码不存在：{code}（请先 POST /api/halls）")
    return dict(row)


def list_halls(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM halls ORDER BY id")]


def create_door(
    conn: sqlite3.Connection, code: str, name: Optional[str],
    hall_a_code: str, hall_b_code: str,
) -> dict[str, Any]:
    if hall_a_code == hall_b_code:
        raise ApiError(422, "一扇门连接的两个展厅必须不同")
    hall_a = get_hall_by_code(conn, hall_a_code)
    hall_b = get_hall_by_code(conn, hall_b_code)
    try:
        cur = conn.execute(
            "INSERT INTO doors(code, name, hall_a_id, hall_b_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, name, hall_a["id"], hall_b["id"], now_iso()),
        )
    except sqlite3.IntegrityError as exc:
        raise ApiError(409, f"门编码已存在：{code}") from exc
    conn.commit()
    return get_door(conn, int(cur.lastrowid))


def get_door(conn: sqlite3.Connection, door_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM doors WHERE id = ?", (door_id,)).fetchone()
    if row is None:
        raise ApiError(404, f"门不存在：id={door_id}")
    return dict(row)


def get_door_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM doors WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, f"门编码不存在：{code}（请先 POST /api/doors）")
    return dict(row)


def list_doors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM doors ORDER BY id")]
    code_by_id = {h["id"]: h["code"] for h in list_halls(conn)}
    for d in rows:
        d["hall_a_code"] = code_by_id.get(d["hall_a_id"])
        d["hall_b_code"] = code_by_id.get(d["hall_b_id"])
    return rows


# ---------------------------------------------------------------- 记录登记

def _resolve_time(occurred_at: Optional[datetime]) -> tuple[int, str]:
    if occurred_at is None:
        us = now_us()
    else:
        us = to_us(occurred_at)
    return us, iso_from_us(us)


def register_door_event(
    conn: sqlite3.Connection, door_code: str, action: str,
    occurred_at: Optional[datetime], actor: Optional[str], note: Optional[str],
    *, source: str = "live", backfill_id: Optional[int] = None,
) -> dict[str, Any]:
    door = get_door_by_code(conn, door_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    reg_seq = dbmod.next_reg_seq(conn)
    cur = conn.execute(
        "INSERT INTO door_events(reg_seq, door_id, action, occurred_at, occurred_us, "
        "source, backfill_id, actor, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (reg_seq, door["id"], action, occurred_iso, occurred_us,
         source, backfill_id, actor, note, now_iso()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT e.*, d.code AS door_code FROM door_events e "
        "JOIN doors d ON d.id = e.door_id WHERE e.id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return dict(row)


def register_check(
    conn: sqlite3.Connection, hall_code: str,
    occurred_at: Optional[datetime], inspector: Optional[str], note: Optional[str],
) -> dict[str, Any]:
    hall = get_hall_by_code(conn, hall_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    reg_seq = dbmod.next_reg_seq(conn)
    cur = conn.execute(
        "INSERT INTO check_records(reg_seq, hall_id, occurred_at, occurred_us, "
        "inspector, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (reg_seq, hall["id"], occurred_iso, occurred_us, inspector, note, now_iso()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT c.*, h.code AS hall_code FROM check_records c "
        "JOIN halls h ON h.id = c.hall_id WHERE c.id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return dict(row)


def list_door_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT e.*, d.code AS door_code FROM door_events e "
            "JOIN doors d ON d.id = e.door_id "
            "ORDER BY e.occurred_us, e.reg_seq, e.id"
        )
    ]


def list_checks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT c.*, h.code AS hall_code FROM check_records c "
            "JOIN halls h ON h.id = c.hall_id "
            "ORDER BY c.occurred_us, c.reg_seq, c.id"
        )
    ]


# ---------------------------------------------------------------- 补登

def _assert_no_duplicate_event(
    conn: sqlite3.Connection, door_id: int, action: str, occurred_us: int,
    *, exclude_backfill: Optional[int] = None,
) -> None:
    row = conn.execute(
        "SELECT id FROM door_events WHERE door_id = ? AND action = ? AND occurred_us = ?",
        (door_id, action, occurred_us),
    ).fetchone()
    if row is not None:
        raise ApiError(
            409,
            f"补登失败：该门在同一实际时刻已有一条 {action} 记录"
            f"（door_event #{row['id']}），不得重复补登。",
        )
    q = (
        "SELECT id FROM backfills WHERE door_id = ? AND action = ? AND occurred_us = ? "
        "AND status = 'pending'"
    )
    params: list[Any] = [door_id, action, occurred_us]
    if exclude_backfill is not None:
        q += " AND id <> ?"
        params.append(exclude_backfill)
    row = conn.execute(q, params).fetchone()
    if row is not None:
        raise ApiError(
            409,
            f"补登失败：已存在同一时刻同一动作的待处理补登单 #{row['id']}。",
        )


def create_backfill(
    conn: sqlite3.Connection, door_code: str, action: str,
    occurred_at: datetime, actor: Optional[str], note: Optional[str],
) -> dict[str, Any]:
    door = get_door_by_code(conn, door_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    if occurred_us > now_us() + 5_000_000:  # 5 秒时钟偏移容忍
        raise ApiError(422, "补登的是漏报的历史事件，实际时刻不能晚于当前时刻。")
    _assert_no_duplicate_event(conn, door["id"], action, occurred_us)
    cur = conn.execute(
        "INSERT INTO backfills(door_id, action, occurred_at, occurred_us, actor, note, "
        "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
        (door["id"], action, occurred_iso, occurred_us, actor, note, now_iso()),
    )
    conn.commit()
    return get_backfill(conn, int(cur.lastrowid))


def get_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT b.*, d.code AS door_code FROM backfills b "
        "JOIN doors d ON d.id = b.door_id WHERE b.id = ?",
        (backfill_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, f"补登单不存在：id={backfill_id}")
    return dict(row)


def list_backfills(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT b.*, d.code AS door_code FROM backfills b "
            "JOIN doors d ON d.id = b.door_id ORDER BY b.id"
        )
    ]


def _validate_backfill_timeline(
    conn: sqlite3.Connection, bf: dict[str, Any], door: dict[str, Any],
) -> Optional[str]:
    """把候选事件放回它的实际时间位置，校验开关动作与门状态是否矛盾。

    初始各门关闭。候选补登记录在 apply 时才分配 reg_seq（必为当前最大），
    因此同一实际时刻的既有记录都排在它之前；用既有记录按“动作绝对置位”
    折叠出候选时刻之前的门状态，再要求候选动作是合法状态迁移：

    * open  要求此前为 closed（否则相当于连续两次开门、中间缺关门）；
    * close 要求此前为 open（否则相当于门本来就关着却补登关门）。

    这就是“补登失败”的确定性判定；失败不写 door_events，原判定不变。
    """
    prior = conn.execute(
        "SELECT action FROM door_events WHERE door_id = ? AND occurred_us <= ? "
        "ORDER BY occurred_us, reg_seq, id",
        (door["id"], bf["occurred_us"]),
    ).fetchall()
    state = "closed"
    for row in prior:
        state = "open" if row["action"] == "open" else "closed"
    if bf["action"] == "open" and state == "open":
        return (
            f"时间线矛盾：在 {bf['occurred_at']} 之前该门按已有记录已处于开启状态，"
            "补登 open 会造成连续开门且缺少对应关门记录。"
        )
    if bf["action"] == "close" and state == "closed":
        return (
            f"时间线矛盾：在 {bf['occurred_at']} 之前该门按已有记录处于关闭状态，"
            "补登 close 缺少此前的开门记录。"
        )
    return None


def apply_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    bf = get_backfill(conn, backfill_id)
    if bf["status"] != "pending":
        raise ApiError(
            409,
            f"补登单 #{backfill_id} 当前状态为 {bf['status']}，不能重复生效。",
        )
    door = get_door(conn, bf["door_id"])

    _assert_no_duplicate_event(
        conn, door["id"], bf["action"], bf["occurred_us"],
        exclude_backfill=backfill_id,
    )
    conflict = _validate_backfill_timeline(conn, bf, door)
    if conflict is not None:
        conn.execute(
            "UPDATE backfills SET status = 'rejected', reason = ?, processed_at = ? "
            "WHERE id = ?",
            (conflict, now_iso(), backfill_id),
        )
        conn.commit()
        raise ApiError(
            409,
            f"补登失败，仍按原门记录判定：{conflict}",
            details={"backfill": get_backfill(conn, backfill_id)},
        )

    # 校验通过：补登成功 -> 写入门记录（source=backfill），随后查询即全量重判。
    event = register_door_event(
        conn, door["code"], bf["action"],
        datetime.fromtimestamp(bf["occurred_us"] / 1_000_000, tz=timezone.utc),
        bf.get("actor"), bf.get("note"),
        source="backfill", backfill_id=backfill_id,
    )
    conn.execute(
        "UPDATE backfills SET status = 'applied', reason = '补登成功，门记录已补齐并参与重判', "
        "applied_event_id = ?, processed_at = ? WHERE id = ?",
        (event["id"], now_iso(), backfill_id),
    )
    conn.commit()
    return {"backfill": get_backfill(conn, backfill_id), "door_event": event}


def cancel_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    bf = get_backfill(conn, backfill_id)
    if bf["status"] != "pending":
        raise ApiError(409, f"补登单 #{backfill_id} 状态为 {bf['status']}，不可取消。")
    conn.execute(
        "UPDATE backfills SET status = 'cancelled', reason = '申请人取消', processed_at = ? "
        "WHERE id = ?",
        (now_iso(), backfill_id),
    )
    conn.commit()
    return get_backfill(conn, backfill_id)


# ---------------------------------------------------------------- 维修工单批量验收

def _door_events_for(conn: sqlite3.Connection, door_id: int) -> list[dict[str, Any]]:
    """单扇门的全部已生效记录，按（实际时刻, 登记序, 行序）排列。"""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM door_events WHERE door_id = ? "
            "ORDER BY occurred_us, reg_seq, id",
            (door_id,),
        )
    ]


def _consumed_event_ids(conn: sqlite3.Connection) -> set[int]:
    """已被任一已验收工单占用的门记录 id（每条记录全库只能用一次）。"""
    ids: set[int] = set()
    for row in conn.execute(
        "SELECT open_event_id, close_event_id FROM acceptance_rounds"
    ):
        ids.add(row["open_event_id"])
        ids.add(row["close_event_id"])
    return ids


def _event_brief(conn: sqlite3.Connection, event_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT e.id, e.reg_seq, e.door_id, e.action, e.occurred_at, e.occurred_us, "
        "e.source, e.backfill_id, e.actor, e.note, d.code AS door_code "
        "FROM door_events e JOIN doors d ON d.id = e.door_id WHERE e.id = ?",
        (event_id,),
    ).fetchone()
    if row is None:  # 门记录只增不删，正常不会走到这里
        raise ApiError(500, f"验收凭据引用的门记录不存在：id={event_id}")
    return dict(row)


def _acceptance_view(conn: sqlite3.Connection, order: dict[str, Any]) -> dict[str, Any]:
    """工单视图：含验收当时配定的每轮开关门记录（凭据）。"""
    rounds = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM acceptance_rounds WHERE order_id = ? ORDER BY round_no",
            (order["id"],),
        )
    ]
    return {
        "order_no": order["order_no"],
        "status": "accepted",
        "door_code": order["door_code"],
        "window_start": order["window_start"],
        "window_end": order["window_end"],
        "rounds_required": order["rounds_required"],
        "rounds_assigned": order["rounds_assigned"],
        "batch_id": order["batch_id"],
        "actor": order.get("actor"),
        "note": order.get("note"),
        "accepted_at": order["created_at"],
        "rounds": [
            {
                "round_no": r["round_no"],
                "open_event": _event_brief(conn, r["open_event_id"]),
                "close_event": _event_brief(conn, r["close_event_id"]),
            }
            for r in rounds
        ],
    }


def create_acceptance_batch(conn: sqlite3.Connection, body: Any) -> dict[str, Any]:
    """批量验收维修工单：整批配齐轮数才写库，否则整批退回、一行不写。

    步骤：批内单号查重 -> 门存在性 -> 单号是否已验收 -> 以当前已生效门
    记录配轮（已占用记录不参与）-> 全部配齐后在**单个事务**内写入批次、
    工单与凭据。配轮期间门岗上报照常入账（互不影响）；本批以配轮时
    读到的已生效记录为准，写入与读取同事务提交，保证“验收以存单时
    已生效的门记录为准”。
    """
    orders = list(body.orders)

    # 1) 批内单号重复 -> 整批退回
    seen: set[str] = set()
    dup_in_batch: set[str] = set()
    for o in orders:
        if o.order_no in seen:
            dup_in_batch.add(o.order_no)
        seen.add(o.order_no)
    if dup_in_batch:
        raise ApiError(
            409,
            "整批退回：批内工单号重复：" + "、".join(sorted(dup_in_batch)),
            details={"duplicates_in_batch": sorted(dup_in_batch)},
        )

    # 2) 门存在性（未知门编码 -> 404）
    door_by_code: dict[str, dict[str, Any]] = {}
    for o in orders:
        if o.door_code not in door_by_code:
            door_by_code[o.door_code] = get_door_by_code(conn, o.door_code)

    # 3) 单号已验收 -> 整批退回
    placeholders = ",".join("?" for _ in orders)
    already = [
        r["order_no"]
        for r in conn.execute(
            f"SELECT order_no FROM work_orders WHERE order_no IN ({placeholders})",
            [o.order_no for o in orders],
        )
    ]
    if already:
        raise ApiError(
            409,
            "整批退回：以下工单号已验收，不得重复验收：" + "、".join(sorted(already)),
            details={"already_accepted": sorted(already)},
        )

    # 4) 以当前已生效门记录为基准配轮（已占用记录全库只用一次）
    consumed = _consumed_event_ids(conn)
    rounds_by_door: dict[int, list] = {}
    for o in orders:
        door = door_by_code[o.door_code]
        if door["id"] not in rounds_by_door:
            events = _door_events_for(conn, door["id"])
            rounds_by_door[door["id"]] = find_candidate_rounds(events, consumed)

    # 5) 按门分组做整批分配（时段可重叠，能配齐就验收）
    demands_by_door: dict[int, list[dict[str, Any]]] = {}
    for idx, o in enumerate(orders):
        door = door_by_code[o.door_code]
        demands_by_door.setdefault(door["id"], []).append(
            {
                "idx": idx,
                "start_us": to_us(o.window_start),
                "end_us": to_us(o.window_end),
                "rounds_required": o.rounds_required,
            }
        )

    assignment: dict[int, list] = {}
    for door_id, demands in demands_by_door.items():
        alloc = allocate_door_rounds(rounds_by_door[door_id], demands)
        if alloc is None:
            shortage = []
            for d in demands:
                o = orders[d["idx"]]
                available = sum(
                    1
                    for r in rounds_by_door[door_id]
                    if d["start_us"] <= r.open_event["occurred_us"]
                    and r.close_event["occurred_us"] <= d["end_us"]
                )
                shortage.append(
                    {
                        "order_no": o.order_no,
                        "door_code": o.door_code,
                        "rounds_required": o.rounds_required,
                        "rounds_available_in_window": available,
                    }
                )
            raise ApiError(
                409,
                "整批退回：以下工单在其试门时段内配不齐所需轮数"
                "（可用轮次已扣除此前验收占用的记录），本批不占用任何记录。",
                details={"shortage": shortage},
            )
        assignment.update(alloc)

    # 6) 全部配齐 -> 单事务写入批次 / 工单 / 凭据
    now = now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO acceptance_batches(order_count, actor, note, created_at) "
            "VALUES (?, ?, ?, ?)",
            (len(orders), body.actor, body.note, now),
        )
        batch_id = int(cur.lastrowid)
        for idx, o in enumerate(orders):
            door = door_by_code[o.door_code]
            rounds = assignment[idx]
            cur = conn.execute(
                "INSERT INTO work_orders(order_no, door_id, window_start, window_end, "
                "window_start_us, window_end_us, rounds_required, rounds_assigned, "
                "batch_id, actor, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    o.order_no,
                    door["id"],
                    iso_from_us(to_us(o.window_start)),
                    iso_from_us(to_us(o.window_end)),
                    to_us(o.window_start),
                    to_us(o.window_end),
                    o.rounds_required,
                    len(rounds),
                    batch_id,
                    body.actor,
                    body.note,
                    now,
                ),
            )
            order_id = int(cur.lastrowid)
            for round_no, rnd in enumerate(rounds, start=1):
                conn.execute(
                    "INSERT INTO acceptance_rounds(order_id, round_no, "
                    "open_event_id, close_event_id) VALUES (?, ?, ?, ?)",
                    (
                        order_id,
                        round_no,
                        rnd.open_event["id"],
                        rnd.close_event["id"],
                    ),
                )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        # 并发验收等极端情况下由 UNIQUE 兜底：单号唯一 / 记录只用一次。
        raise ApiError(
            409,
            "整批退回：验收写入与既有数据冲突（单号唯一、每条门记录只能用一次），"
            f"本批未占用任何记录。冲突信息：{exc}",
        ) from exc

    accepted = [
        _acceptance_view(conn, dict(row))
        for row in conn.execute(
            "SELECT w.*, d.code AS door_code FROM work_orders w "
            "JOIN doors d ON d.id = w.door_id WHERE w.batch_id = ? ORDER BY w.id",
            (batch_id,),
        )
    ]
    return {
        "batch_id": batch_id,
        "accepted": True,
        "order_count": len(accepted),
        "orders": accepted,
        "message": (
            f"整批验收通过：{len(accepted)} 张工单全部配齐轮数；"
            "凭据以存单时已生效的门记录为准，后续补登不改变已配凭据。"
        ),
    }


def list_acceptances(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT w.*, d.code AS door_code FROM work_orders w "
            "JOIN doors d ON d.id = w.door_id ORDER BY w.id"
        )
    ]
    return [_acceptance_view(conn, row) for row in rows]


def get_acceptance_by_order_no(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT w.*, d.code AS door_code FROM work_orders w "
        "JOIN doors d ON d.id = w.door_id WHERE w.order_no = ?",
        (order_no,),
    ).fetchone()
    if row is None:
        raise ApiError(404, f"工单未验收（查无此单号）：{order_no}")
    view = _acceptance_view(conn, dict(row))
    view["credential_note"] = (
        "以上为验收当时配定的开关门记录（凭据）；验收后即使补登新记录"
        "改变了这些记录的“紧接”关系，本凭据也不变，且每条记录仍全库只用一次。"
    )
    return view


def reset_demo(conn: sqlite3.Connection, confirm: bool) -> dict[str, Any]:
    if not confirm:
        raise ApiError(
            400,
            "重置会清空全部展厅/门/记录；如确需重置，请在请求体中传 \"confirm\": true。",
        )
    dbmod.reset_all(conn, seed=True)
    return {"reset": True, "seeded_halls": dbmod.SEED_HALLS, "seeded_doors": dbmod.SEED_DOORS}
