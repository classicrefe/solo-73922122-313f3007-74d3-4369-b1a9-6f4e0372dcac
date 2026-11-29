# /docs 演示：更正记录与试锁失败后的无解诊断

本目录配合服务的 Swagger UI（启动后打开 <http://127.0.0.1:8000/docs>）演示两件事：

1. **场记更正道具记录**：更正永远保存，该镜原锁片保留；之后所有重查都按新记录和实际锁片判断。
2. **试锁/改选被拒（HTTP 409）后的诊断**：用「试选素材 + 其他已锁素材」一起求解，区分三种无解原因；原锁不动，回执另给保留原锁后的整场结果。

- `demo.py`：可直接运行的端到端脚本（仅用 Python 标准库）。
- `sample-responses.json`：对本地真实服务实测抓到的响应样例（更正回执、`NO_GLOBAL_SELECTION` 整场、409 试锁回执）。

## 一、启动

```bash
docker compose up --build
# 浏览器打开 http://127.0.0.1:8000/docs
# 另开终端跑脚本（容器内或本机均可，脚本只依赖标准库）：
python3 docs/demo.py
```

不用 Docker 时（本机 Python）：

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
BASE_URL=http://127.0.0.1:8000 python3 docs/demo.py
```

## 二、场景设定

一场 3 个镜头、1 件道具（杯子）的戏，杯子状态沿剪辑顺序演变。

| 镜头 | 素材 | 杯子 head | 杯子 tail |
| --- | --- | --- | --- |
| 镜头 1 | 1A（唯一，随后锁定） | 桌上 | 桌上 |
| 镜头 2 | 2A | 桌上 | 桌上 |
| 镜头 2 | 2B | 手里 | 手里 |
| 镜头 3 | 3A（唯一，随后锁定） | 桌上（初始） | 桌上（初始） |

初始时整场可接：`1A(桌上) → 2A(桌上) → 3A(桌上)`，镜头 1 锁 1A、镜头 3 锁 3A。

## 三、在 Swagger UI 里逐步操作

### 步骤 1：场记更正镜头 3（`PUT /api/shots/{sid}/takes/{tid}/props/{pid}`）

把镜头 3 的 3A 记录从「桌上/桌上」更正为「手里/手里」。

- 回执 `saved=true`，且 `lock` 仍是镜头 3 上的 **3A**（更正不解锁）。
- 回执里的 `plan.feasible` 立刻变成 `false`——重查已按新记录计算。

### 步骤 2：查整场（`GET /api/scene`）——接点分别可接，却拼不完整场

更正后两个接点其实**各自都有可接组合**：

- 接点 1→2：`1A(桌上尾)` 与 `2A(桌上头)` 可接；
- 接点 2→3：`2B(手里尾)` 与 `3A(手里头)` 可接。

但镜头 2 不可能同时是 2A 又是 2B，所以整场拼不起来。接口返回
`reasons[0].code = NO_GLOBAL_SELECTION`（不再误报成「某接点没有素材可接」），
并在 `segment_witness` 中给出：

- `start_position=1, end_position=3`：最短冲突连续镜头段；
- `middle_shot_position=2`：其中一个中间镜头（镜头 2）；
- `left_finishing_takes`：镜头 2 上**能接完左段**的全部素材——只有 `2A`，附左段选法 `1A → 2A`；
- `right_finishing_takes`：镜头 2 上**能接完右段**的全部素材——只有 `2B`，附右段选法 `2B → 3A`；
- 两组中间素材（`{2A}` 与 `{2B}`）没有交集：两段都含中间镜头、各自能接完，却用不上同一条中间素材。

### 步骤 3：试锁镜头 2 的 2A（`POST /api/shots/{sid}/lock`，body `{"take_id": 2A 的 id}`）

预期 **HTTP 409**：

- `reason.trial_locks` 列出本次试算中当作锁片的全部素材：
  - 镜头 1 的 `1A`、镜头 3 的 `3A`，`is_trial_candidate=false`（其他已锁素材）；
  - 镜头 2 的 `2A`，`is_trial_candidate=true`（本次试选素材）。
- `reason.reasons` 用这套试算锁片求解得到：镜头 2 固定为 2A 后，接点 2→3 两侧再无可接组合，
  返回 `CUT_STATE_MISMATCH` + `NO_SUPPORTING_TAKE`，并标明失败接点、道具与两侧状态。
- `changed=false`、`kept_lock`/`plan.locked_takes` 表明镜头 1、镜头 3 的**原锁原样保留**，镜头 2 没有被锁。
- `plan` 字段是**保留原锁后**重新计算的整场结果（这里仍为 `feasible=false`，原因是步骤 1 的更正）。

### 步骤 4：改回记录，整场恢复（再次 `PUT` 镜头 3 的记录为「桌上/桌上」）

`plan.feasible` 回到 `true`，并给出完整选法 `1A → 2A → 3A`。说明重查始终以**最新记录 + 实际锁片**为准。

## 四、无解三分类（修复后的判定口径）

| 类别 | 触发条件 | reason code |
| --- | --- | --- |
| 某镜没有可用素材 | 镜头无素材 / 素材全部自身首尾不一致 / 锁片已删 / 已锁素材自身冲突 | `SHOT_WITHOUT_TAKES`、`NO_VALID_TAKE`、`LOCKED_TAKE_MISSING`、`WITHIN_TAKE_INCONSISTENT` |
| 某个接点没有可接组合 | 两侧镜头的**全部**素材组合都在该接点接不上 | `CUT_STATE_MISMATCH` + `NO_SUPPORTING_TAKE` |
| 接点分别可接却拼不完整场 | 每个接点都有可接组合，但无一条素材链贯穿整场 | `NO_GLOBAL_SELECTION`（带 `segment_witness` 两侧选法） |

`demo.py` 与 `sample-responses.json` 覆盖了第 2、3 类以及更正保留锁片、试锁 409 的完整回执。
