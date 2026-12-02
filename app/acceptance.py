"""维修工单批量验收的配轮引擎（纯计算，不碰数据库）。

规则口径（与任务描述逐条对应）
--------------------------------
1. **一轮** = 一扇门的已生效记录中，一条开门记录**紧接**一条关门记录，
   且两条的实际时刻都落在工单试门时段内（含两端）。
   “紧接”指按 ``(实际时刻 occurred_us, 登记顺序 reg_seq)`` 排序后的相邻两条；
   同刻记录按全局登记序定先后。
2. **每条记录只能用一次**：已被任一已验收工单占用的开门/关门记录，
   不再参与后续任何批次的配对。配对结构先在完整记录序列上确定
   （“紧接”是物理时序关系，不因记录被占用而改变），再过滤掉含已占用
   记录的候选轮次——因此后来的补登即使给某条记录“配上了另一条记录”，
   该记录也仍然不可复用。
3. **整批原子**：一批工单统一配轮，全部配齐才验收写库；配不齐（或单号
   冲突）整批退回，不占用任何记录。
4. **时段可重叠**：同一批内多张单的时段可以重叠，只要整批能配齐轮数
   就验收。配轮按“槽位扫描 + 最早截止优先”分配，对区间需求是最优的
   （存在可行分配时一定能找到），且结果确定（同优先级按报单先后）。

为什么按门分组 + 槽位扫描就够？
--------------------------------
候选轮次由同一扇门记录序列中互不相交的相邻 (open, close) 对构成，
因此轮次之间不共享记录，每个候选轮次就是一个带时刻的“槽位”。
槽位的 open/close 时刻都随序号单调，故每张工单可用的槽位是一段
**连续区间** [L, R]（open 不早于时段起、close 不晚于时段止）。
“槽位在数轴上、需求是连续区间”的分配问题，用
“按槽位时刻升序扫描，分给当前可接且截止最早（R 最小）的单”
这一贪心即是最优分配（区间图上的经典结论，可用交换论证证明）。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class CandidateRound:
    """一对可配轮的开关门记录（同一扇门、相邻、未被占用）。"""

    door_id: int
    open_event: dict[str, Any]
    close_event: dict[str, Any]

    @property
    def sort_key(self) -> tuple[int, int]:
        """轮次排序键：开门记录的实际时刻 + 登记序。"""
        return (self.open_event["occurred_us"], self.open_event["reg_seq"])


def find_candidate_rounds(
    events: list[dict[str, Any]], consumed_event_ids: set[int]
) -> list[CandidateRound]:
    """在单扇门**已排序**（occurred_us, reg_seq, id）的已生效记录上找可用轮次。

    配对扫描在完整序列上进行：``open`` 后紧邻 ``close`` 即构成一轮，
    扫描指针一次跳过这两条（配对结构只取决于记录序列本身）；
    含已占用记录的轮次被过滤，不再可用。
    """
    rounds: list[CandidateRound] = []
    i = 0
    n = len(events)
    while i + 1 < n:
        cur, nxt = events[i], events[i + 1]
        if cur["action"] == "open" and nxt["action"] == "close":
            if (
                cur["id"] not in consumed_event_ids
                and nxt["id"] not in consumed_event_ids
            ):
                rounds.append(
                    CandidateRound(
                        door_id=cur["door_id"], open_event=cur, close_event=nxt
                    )
                )
            i += 2
        else:
            i += 1
    return rounds


def allocate_door_rounds(
    rounds: list[CandidateRound], demands: list[dict[str, Any]]
) -> Optional[dict[int, list[CandidateRound]]]:
    """为**同一扇门**的若干工单分配轮次。

    ``rounds``：该门当前可用的候选轮次（任意顺序，函数内自行排序）。
    ``demands``：``[{"idx", "start_us", "end_us", "rounds_required"}]``，
    ``idx`` 为批内序号（0 起，作为同优先级的平局依据）。

    返回 ``{idx: [CandidateRound, ...]}``（每单恰好配齐所需轮数，按时刻
    升序）；只要有一张单配不齐就返回 ``None``（调用方整批退回）。
    """
    if not demands:
        return {}

    slots = sorted(rounds, key=lambda r: r.sort_key)
    open_us = [r.open_event["occurred_us"] for r in slots]
    close_us = [r.close_event["occurred_us"] for r in slots]

    # 每张单可用的槽位连续区间 [L, R]：open 不早于时段起 且 close 不晚于时段止。
    infos: list[dict[str, Any]] = []
    for d in demands:
        left = bisect_left(open_us, d["start_us"])
        right = bisect_right(close_us, d["end_us"]) - 1
        infos.append({**d, "L": left, "R": right, "got": []})

    # 槽位按时刻升序扫描：分给“可接且截止最早”的单（平局按报单先后）。
    for i, slot in enumerate(slots):
        best: Optional[dict[str, Any]] = None
        for info in infos:
            if (
                info["L"] <= i <= info["R"]
                and len(info["got"]) < info["rounds_required"]
            ):
                if best is None or (info["R"], info["idx"]) < (
                    best["R"],
                    best["idx"],
                ):
                    best = info
        if best is not None:
            best["got"].append(slot)

    if any(len(info["got"]) != info["rounds_required"] for info in infos):
        return None
    return {info["idx"]: info["got"] for info in infos}
