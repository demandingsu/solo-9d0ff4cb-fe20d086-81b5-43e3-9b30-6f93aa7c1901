#!/usr/bin/env python3
"""维修工单批量验收 · 端到端实测脚本：对运行中的服务（Docker Compose 或
本地 uvicorn）跑通任务点名的三条主线：

A. 时段重叠仍能验收：同一批两张单试门时段重叠，整批配齐轮数即验收，
   两张单各自分到互不相同的开关门记录；
B. 两批争用：第一批验收占用记录后，第二批时段重叠、轮数配不齐被整批
   退回（不占用任何记录），改小轮数后用剩余记录验收成功；
C. 补登后的凭据查询：验收后补登新记录（甚至给已占用记录“配上”另一条
   记录），凭单号查到的仍是验收当时的开关门记录，被占用记录依旧不可复用，
   全新补登的记录则可配给新工单。

另覆盖：一轮的判定（开门紧接关门、含时段两端）、批内单号重复 / 单号已
验收整批退回、参数校验。

仅使用 Python 标准库，目标地址由 --base-url 指定，默认 http://127.0.0.1:8000。
用法：
    python3 scripts/e2e_acceptance.py
    python3 scripts/e2e_acceptance.py --base-url http://localhost:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone


class Runner:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    # ------------------------------------------------------------ HTTP
    def call(self, method: str, path: str, body: dict | None = None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {url}：{exc.reason}。请先启动服务（docker compose up 或 uvicorn）。")

    # ------------------------------------------------------------ 断言
    def check(self, title: str, cond: bool, detail: str = ""):
        if cond:
            self.passed += 1
            print(f"  ✅ PASS | {title}")
        else:
            self.failed += 1
            self.failures.append(title)
            print(f"  ❌ FAIL | {title} {('— ' + detail) if detail else ''}")

    def step(self, n: int, title: str):
        print(f"\n── 步骤 {n:02d} · {title}")

    def ago(self, minutes: float) -> str:
        t = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        return t.isoformat()

    # ------------------------------------------------------------ 业务辅助
    def make_door(self, tag: str) -> str:
        h1, h2, door = f"H{tag}A", f"H{tag}B", f"D{tag}"
        self.call("POST", "/api/halls", {"code": h1, "name": f"验收实测厅-{tag}A"})
        self.call("POST", "/api/halls", {"code": h2, "name": f"验收实测厅-{tag}B"})
        st, body = self.call("POST", "/api/doors",
                             {"code": door, "hall_a_code": h1, "hall_b_code": h2})
        assert st == 201, (st, body)
        return door

    def door_event(self, door: str, action: str, when: str) -> dict:
        st, body = self.call("POST", "/api/door-events",
                             {"door_code": door, "action": action, "occurred_at": when})
        assert st == 201, (st, body)
        return body["door_event"]

    def add_round(self, door: str, open_min: float, close_min: float) -> tuple[dict, dict]:
        o = self.door_event(door, "open", self.ago(open_min))
        c = self.door_event(door, "close", self.ago(close_min))
        return o, c

    @staticmethod
    def order(order_no: str, door: str, start: str, end: str, k: int) -> dict:
        return {
            "order_no": order_no,
            "door_code": door,
            "window_start": start,
            "window_end": end,
            "rounds_required": k,
        }

    @staticmethod
    def used_ids(view: dict) -> list[int]:
        ids: list[int] = []
        for rnd in view["rounds"]:
            ids.append(rnd["open_event"]["id"])
            ids.append(rnd["close_event"]["id"])
        return ids

    def run(self) -> int:
        print("=" * 78)
        print("维修工单批量验收 · 端到端实测")
        print(f"目标服务: {self.base}")
        print(f"时间基准: {datetime.now(timezone.utc).isoformat()}")
        print("=" * 78)

        status, health = self.call("GET", "/api/health")
        self.check("健康检查 /api/health 返回 200",
                   status == 200 and health.get("status") == "ok",
                   f"status={status}, body={health}")

        run = time.strftime("%m%d%H%M%S")
        door_a = self.make_door(f"A{run}")
        door_b = self.make_door(f"B{run}")
        door_c = self.make_door(f"C{run}")
        wo = lambda suffix: f"WO-{run}-{suffix}"

        # ============================================================ A 线
        print("\n" + "■" * 36 + " 主线 A：时段重叠仍能验收 " + "■" * 36)
        self.step(1, f"门 {door_a} 登记 4 轮试门记录（开-关紧接成对）")
        r1 = self.add_round(door_a, 240, 238)   # R1: -240m ~ -238m
        r2 = self.add_round(door_a, 230, 228)   # R2
        r3 = self.add_round(door_a, 220, 218)   # R3
        r4 = self.add_round(door_a, 210, 208)   # R4
        print(f"     R1={r1[0]['id']}/{r1[1]['id']} R2={r2[0]['id']}/{r2[1]['id']} "
              f"R3={r3[0]['id']}/{r3[1]['id']} R4={r4[0]['id']}/{r4[1]['id']}")

        self.step(2, "同一批报两张单：A1 窗口覆盖 R2/R3 要 1 轮，A2 窗口覆盖 R3/R4 要 2 轮，"
                     "两窗重叠 [-225m,-215m]")
        st, body = self.call("POST", "/api/acceptances", {
            "actor": "领班-老赵",
            "orders": [
                self.order(wo("A1"), door_a, self.ago(235), self.ago(215), 1),
                self.order(wo("A2"), door_a, self.ago(225), self.ago(205), 2),
            ],
        })
        self.check("时段重叠的整批验收返回 201", st == 201, f"{st} {body}")
        a1 = next(o for o in body["orders"] if o["order_no"] == wo("A1"))
        a2 = next(o for o in body["orders"] if o["order_no"] == wo("A2"))
        self.check("A1 配到 1 轮（R2：窗口内最早可用）",
                   self.used_ids(a1) == [r2[0]["id"], r2[1]["id"]],
                   str(a1["rounds"]))
        self.check("A2 配到 2 轮（R3、R4）",
                   self.used_ids(a2) == [r3[0]["id"], r3[1]["id"], r4[0]["id"], r4[1]["id"]],
                   str(a2["rounds"]))
        self.check("两单凭据无交集（每条记录只用一次）",
                   not (set(self.used_ids(a1)) & set(self.used_ids(a2))))
        self.check("A2 两轮的单内序号依次为 1、2",
                   [r["round_no"] for r in a2["rounds"]] == [1, 2])

        self.step(3, "凭单号查询验收当时用到的开关门记录")
        st, got = self.call("GET", f"/api/acceptances/{wo('A2')}")
        self.check("GET /api/acceptances/{order_no} 返回 200", st == 200, f"{st}")
        self.check("凭据即 A2 验收时配到的 R3/R4 四条记录",
                   self.used_ids(got) == [r3[0]["id"], r3[1]["id"], r4[0]["id"], r4[1]["id"]])
        self.check("凭据含记录明细（动作/实际时刻/来源）",
                   got["rounds"][0]["open_event"]["action"] == "open"
                   and got["rounds"][0]["open_event"]["occurred_at"]
                   and got["rounds"][0]["open_event"]["source"] == "live")
        st, all_orders = self.call("GET", "/api/acceptances")
        self.check("已验收工单列表含 A1/A2",
                   {wo("A1"), wo("A2")} <= {o["order_no"] for o in all_orders})

        self.step(4, "整批退回情形：批内单号重复 / 单号已验收")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("DUP"), door_a, self.ago(245), self.ago(235), 1),
            self.order(wo("DUP"), door_a, self.ago(245), self.ago(235), 1),
        ]})
        self.check("批内单号重复 -> 409 整批退回",
                   st == 409 and "批内工单号重复" in body.get("detail", ""), f"{st} {body}")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("A1"), door_a, self.ago(245), self.ago(235), 1),
        ]})
        self.check("单号已验收 -> 409 整批退回",
                   st == 409 and "已验收" in body.get("detail", ""), f"{st} {body}")
        st, all_orders = self.call("GET", "/api/acceptances")
        self.check("两次退回均未落单（仍只有 A1/A2 两张本批单）",
                   sum(1 for o in all_orders if o["order_no"].startswith(f"WO-{run}-")) == 2)

        # ============================================================ B 线
        print("\n" + "■" * 36 + " 主线 B：两批争用同一批门记录 " + "■" * 36)
        self.step(5, f"门 {door_b} 登记 2 轮试门记录")
        b_r1 = self.add_round(door_b, 120, 118)
        b_r2 = self.add_round(door_b, 110, 108)

        self.step(6, "第一批：B1 要 1 轮 -> 验收，占用最早一轮")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("B1"), door_b, self.ago(125), self.ago(105), 1),
        ]})
        self.check("第一批验收 201", st == 201, f"{st} {body}")
        self.check("B1 配到最早一轮（R1）",
                   self.used_ids(body["orders"][0]) == [b_r1[0]["id"], b_r1[1]["id"]])

        self.step(7, "第二批：B2 时段重叠、要 2 轮 -> 只剩 1 轮，整批退回且不占用记录")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("B2"), door_b, self.ago(125), self.ago(105), 2),
        ]})
        self.check("配不齐 -> 409 整批退回",
                   st == 409 and "配不齐" in body.get("detail", ""), f"{st} {body}")
        short = (body.get("details") or {}).get("shortage", [{}])[0]
        self.check("退回明细：所需 2 轮、当前可用 1 轮",
                   short.get("rounds_required") == 2
                   and short.get("rounds_available_in_window") == 1, str(short))
        st, _ = self.call("GET", f"/api/acceptances/{wo('B2')}")
        self.check("被退回的 B2 未落单（查询 404）", st == 404, f"{st}")

        self.step(8, "B2 改要 1 轮再报 -> 用剩余的 R2 验收；B1 凭据不变")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("B2"), door_b, self.ago(125), self.ago(105), 1),
        ]})
        self.check("B2 改小轮数后验收 201", st == 201, f"{st} {body}")
        self.check("B2 配到剩余的 R2（第一批占用的记录不可复用）",
                   self.used_ids(body["orders"][0]) == [b_r2[0]["id"], b_r2[1]["id"]])
        st, got = self.call("GET", f"/api/acceptances/{wo('B1')}")
        self.check("B1 凭据仍是 R1，不受后续批次影响",
                   self.used_ids(got) == [b_r1[0]["id"], b_r1[1]["id"]])

        # ============================================================ C 线
        print("\n" + "■" * 30 + " 主线 C：补登后的凭据查询与记录单用 " + "■" * 30)
        self.step(9, f"门 {door_c} 登记一轮并验收 C1（占用该轮两条记录）")
        c_o1, c_c1 = self.add_round(door_c, 100, 90)   # 一轮：-100m 开、-90m 关
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("C1"), door_c, self.ago(105), self.ago(85), 1),
        ]})
        self.check("C1 验收 201", st == 201, f"{st} {body}")
        self.check("C1 配到该轮", self.used_ids(body["orders"][0]) == [c_o1["id"], c_c1["id"]])

        self.step(10, "补登一条 -95m 的关门（落在 C1 凭据的开、关之间）")
        st, body = self.call("POST", "/api/door-events/backfill", {
            "door_code": door_c, "action": "close", "occurred_at": self.ago(95),
            "note": "漏报关门补登",
        })
        self.check("补登成功 201（source=backfill）",
                   st == 201 and body.get("door_event", {}).get("source") == "backfill",
                   f"{st} {body}")
        bf_close_id = body["door_event"]["id"]

        self.step(11, "★补登后的凭据查询：C1 凭据仍是验收当时的开/关记录")
        st, got = self.call("GET", f"/api/acceptances/{wo('C1')}")
        self.check("凭单号查询返回 200", st == 200, f"{st}")
        self.check("凭据不受补登影响：仍是最初的开/关两条记录",
                   self.used_ids(got) == [c_o1["id"], c_c1["id"]],
                   str(got.get("rounds")))

        self.step(12, "★每条记录只能用一次：补登虽给已占用的开门记录配上了新关门，仍不可复用")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("C2"), door_c, self.ago(105), self.ago(85), 1),
        ]})
        self.check("新单 C2 在同一时段要 1 轮 -> 409 整批退回",
                   st == 409, f"{st} {body}")
        st, _ = self.call("GET", f"/api/acceptances/{wo('C2')}")
        self.check("C2 未落单", st == 404, f"{st}")

        self.step(13, "补登一对全新开/关记录 -> 新工单 C3 用新记录验收成功")
        st, body = self.call("POST", "/api/door-events/backfill", {
            "door_code": door_c, "action": "open", "occurred_at": self.ago(60),
        })
        self.check("补登 open 成功", st == 201, f"{st} {body}")
        new_open_id = body["door_event"]["id"]
        st, body = self.call("POST", "/api/door-events/backfill", {
            "door_code": door_c, "action": "close", "occurred_at": self.ago(58),
        })
        self.check("补登 close 成功", st == 201, f"{st} {body}")
        new_close_id = body["door_event"]["id"]
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("C3"), door_c, self.ago(62), self.ago(55), 1),
        ]})
        self.check("C3 用补登的新记录验收 201", st == 201, f"{st} {body}")
        self.check("C3 凭据正是补登的那对记录",
                   self.used_ids(body["orders"][0]) == [new_open_id, new_close_id])
        st, got = self.call("GET", f"/api/acceptances/{wo('C1')}")
        self.check("C1 凭据第三次核对仍不变",
                   self.used_ids(got) == [c_o1["id"], c_c1["id"]])

        # ============================================================ 附加口径
        print("\n" + "■" * 30 + " 附加校验：一轮的判定与时段边界 " + "■" * 30)
        self.step(14, "一轮 = 开门紧接关门；open,open,close 只算一轮；时段含两端")
        door_d = self.make_door(f"D{run}")
        self.door_event(door_d, "open", self.ago(50))
        # 先取定时刻再登记，保证窗口与事件时刻严格一致（含两端判定）
        t_open, t_close = self.ago(49), self.ago(48)
        d_o2 = self.door_event(door_d, "open", t_open)
        d_c2 = self.door_event(door_d, "close", t_close)
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("D1"), door_d, self.ago(55), self.ago(45), 2),
        ]})
        self.check("open,open,close 序列要 2 轮 -> 409（只有 1 轮）",
                   st == 409, f"{st} {body}")
        st, body = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("D1"), door_d, t_open, t_close, 1),
        ]})
        self.check("窗口恰好等于开/关时刻（含两端）-> 201",
                   st == 201, f"{st} {body}")
        self.check("配到的是后一对 (open@-49m, close@-48m)",
                   st == 201 and self.used_ids(body["orders"][0]) == [d_o2["id"], d_c2["id"]])

        self.step(15, "参数校验：未知门 404 / 时段倒置 422 / 轮数为 0 422 / 空批 422")
        st, _ = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("E1"), "NO-SUCH-DOOR", self.ago(10), self.ago(5), 1),
        ]})
        self.check("未知门编码 -> 404", st == 404, f"{st}")
        st, _ = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("E2"), door_d, self.ago(5), self.ago(10), 1),
        ]})
        self.check("时段起>止 -> 422", st == 422, f"{st}")
        st, _ = self.call("POST", "/api/acceptances", {"orders": [
            self.order(wo("E3"), door_d, self.ago(10), self.ago(5), 0),
        ]})
        self.check("所需轮数为 0 -> 422", st == 422, f"{st}")
        st, _ = self.call("POST", "/api/acceptances", {"orders": []})
        self.check("空批 -> 422", st == 422, f"{st}")

        # ============================================================ 汇总
        print("\n" + "=" * 78)
        print(f"实测汇总：通过 {self.passed} 项，失败 {self.failed} 项")
        if self.failures:
            print("失败项：")
            for f in self.failures:
                print(f"  - {f}")
        st, final = self.call("GET", "/api/acceptances")
        mine = [o["order_no"] for o in final if o["order_no"].startswith(f"WO-{run}-")]
        print(f"本次实测落单的工单: {mine}")
        print("=" * 78)
        return 1 if self.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="维修工单批量验收端到端实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000",
                        help="服务地址，默认 http://127.0.0.1:8000")
    args = parser.parse_args()
    return Runner(args.base_url).run()


if __name__ == "__main__":
    sys.exit(main())
