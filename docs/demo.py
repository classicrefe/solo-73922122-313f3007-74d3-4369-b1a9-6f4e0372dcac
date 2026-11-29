#!/usr/bin/env python3
"""场记看板 /docs 演示：更正记录 + 试锁失败后的无解诊断。

只用标准库，跑在容器里的同一个服务上（默认 http://127.0.0.1:8000）：

    python3 docs/demo.py
    BASE_URL=http://127.0.0.1:8011 python3 docs/demo.py   # 本地自启服务时

脚本按顺序演示：

  0. 一场可接的三镜戏，先锁住镜头 1、镜头 3；
  1. 场记更正镜头 3 的道具记录——更正照常保存，原锁片保留，重查按新记录；
  2. 更正后整场变成「接点分别可接却拼不完整场」，GET /api/scene 返回
     NO_GLOBAL_SELECTION，附最短冲突段、中间镜头与两侧选法见证；
  3. 试锁镜头 2 被 409 退回：用试选素材 + 其他已锁素材一起诊断，
     原锁不动，回执另给保留原锁后的整场结果；
  4. 把记录改回可接状态，整场恢复有解。

道具「杯子」的状态沿剪辑顺序演变：桌上 → 桌上 → 手里（更正前为桌上）。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def heading(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> int:
    heading("0. 重置场次并搭一场三镜戏（道具：杯子）")
    call("DELETE", "/api/scene")
    cup = call("POST", "/api/props", {"name": "杯子"})[1]["id"]
    shots = [call("POST", "/api/shots", {})[1]["id"] for _ in range(3)]
    t1 = call("POST", f"/api/shots/{shots[0]}/takes", {})[1]["id"]
    t2 = call("POST", f"/api/shots/{shots[1]}/takes", {})[1]["id"]   # 2A 桌上
    t3 = call("POST", f"/api/shots/{shots[1]}/takes", {})[1]["id"]   # 2B 手里
    t4 = call("POST", f"/api/shots/{shots[2]}/takes", {})[1]["id"]   # 3A

    def record(shot_id: int, take_id: int, head: str | None, tail: str | None) -> None:
        status, _ = call(
            "PUT",
            f"/api/shots/{shot_id}/takes/{take_id}/props/{cup}",
            {"head": head, "tail": tail, "changeable": False},
        )
        assert status == 200

    record(shots[0], t1, "桌上", "桌上")
    record(shots[1], t2, "桌上", "桌上")
    record(shots[1], t3, "手里", "手里")
    record(shots[2], t4, "桌上", "桌上")  # 初始：镜头 3 从「桌上」入画

    status, payload = call("POST", f"/api/shots/{shots[0]}/lock", {"take_id": t1})
    print(f"锁镜头 1 -> HTTP {status}")
    status, payload = call("POST", f"/api/shots/{shots[2]}/lock", {"take_id": t4})
    print(f"锁镜头 3 -> HTTP {status}")
    status, scene = call("GET", "/api/scene")
    print("整场 feasible =", scene["plan"]["feasible"],
          "| 选法 =", [i["take_label"] for i in scene["plan"]["selection"]])

    heading("1. 场记更正镜头 3 的记录：片头/片尾 桌上 -> 手里（更正优先，锁片保留）")
    status, payload = call(
        "PUT",
        f"/api/shots/{shots[2]}/takes/{t4}/props/{cup}",
        {"head": "手里", "tail": "手里", "changeable": False},
    )
    print(f"HTTP {status} | saved = {payload['saved']}")
    print("该镜锁片仍在 =", payload["lock"] and payload["lock"]["take_label"])
    print("更正后整场 feasible =", payload["plan"]["feasible"])

    heading("2. 查整场：接点分别可接，却拼不完整场 -> NO_GLOBAL_SELECTION")
    status, scene = call("GET", "/api/scene")
    reason = next(r for r in scene["plan"]["reasons"] if r["code"] == "NO_GLOBAL_SELECTION")
    print(reason["message"])
    witness = reason["segment_witness"]
    print("\n最短冲突段: 镜头", witness["start_position"], "->", witness["end_position"],
          "| 中间镜头:", witness["middle_shot_position"], witness["middle_shot_label"])
    for option in witness["left_finishing_takes"]:
        chain = " -> ".join(
            f"{i['shot_label']}·{i['take_label']}({i['tail_states']['杯子']})"
            for i in option["selection"]
        )
        print(f"  能接完左段的中间素材 {option['middle_take']['take_label']}: {chain}")
    for option in witness["right_finishing_takes"]:
        chain = " -> ".join(
            f"{i['shot_label']}·{i['take_label']}({i['head_states']['杯子']})"
            for i in option["selection"]
        )
        print(f"  能接完右段的中间素材 {option['middle_take']['take_label']}: {chain}")
    left_labels = {o["middle_take"]["take_label"] for o in witness["left_finishing_takes"]}
    right_labels = {o["middle_take"]["take_label"] for o in witness["right_finishing_takes"]}
    print("两组中间素材交集 =", left_labels & right_labels, "（空集 => 无同一条素材贯穿整场）")

    heading("3. 试锁镜头 2 的 2A（桌上）：预期 409，原锁保留并附保留原锁的整场结果")
    status, payload = call("POST", f"/api/shots/{shots[1]}/lock", {"take_id": t2})
    print("HTTP", status, "| changed =", payload["changed"])
    print("试算锁片 trial_locks:")
    show(payload["reason"]["trial_locks"])
    print("失败原因 codes =", [r["code"] for r in payload["reason"]["reasons"]])
    print(payload["reason"]["reasons"][0]["message"])
    print("\n保留原锁后的整场 plan.feasible =", payload["plan"]["feasible"])
    print("回执中保留的锁片 =",
          [(l["shot_position"], l["take_label"]) for l in payload["plan"]["locked_takes"]])
    status, scene = call("GET", "/api/scene")
    print("库中实际锁片 =",
          [(l["shot_position"], l["take_label"]) for l in scene["locks"]],
 "（镜头 2 未被锁，镜头 1/3 原锁不动）")

    heading("4. 场记把镜头 3 改回「桌上」：重查按新记录，整场恢复有解")
    status, payload = call(
        "PUT",
        f"/api/shots/{shots[2]}/takes/{t4}/props/{cup}",
        {"head": "桌上", "tail": "桌上", "changeable": False},
    )
    print(f"HTTP {status} | feasible = {payload['plan']['feasible']}")
    print("完整选法 =",
          [(i["shot_position"], i["take_label"]) for i in payload["plan"]["selection"]])
    print("\n演示完成。可在浏览器打开", BASE_URL + "/docs", "逐项重放上述请求。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
