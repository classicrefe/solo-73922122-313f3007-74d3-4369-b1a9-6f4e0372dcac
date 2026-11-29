# 场记 · 剪辑连续性与选片

一场戏的道具连续性看板。FastAPI + SQLite，一个服务实例只管一场戏。

## 启动

```bash
docker compose up --build
```

然后打开 <http://127.0.0.1:8000/docs> 试选片（Swagger UI 可直接发请求）。
数据落在命名卷 `continuity-data` 的 `/data/scene.db`。

本机没有 Docker 时可直接跑：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 业务规则

- 整场最多 **8 个镜头**（按剪辑顺序，位置 1..8），**每镜最多 3 条素材**，**整场最多 3 件道具**。
- 每条素材对每件道具记一条记录：`head`（片头状态）、`tail`（片尾状态）、`changeable`（本条内是否允许变化）。
- **未入镜留空**：`head`/`tail` 传 `null`（或整条记录不存在）。空白是一种状态，接点两侧「未入镜 vs 有值」同样算接不上。
- **单条规则**：未标 `changeable` 的道具，片头必须等于片尾；即使两边都未入镜也算一致。`changeable=true` 才允许条内变化。
- **接点规则**：相邻镜头所选两条素材，左侧片尾必须等于右侧片头（逐件道具）。
- **每镜一条**：一套选法为每个镜头各取一条素材，且必须包含全部已锁素材。求解器在 ≤8×3 的规模上做弧一致性 + 精确判定，`无解` 是穷尽后的结论。
- **锁定/改选**：提交时按库中道具记录与其它已锁素材重算整场；接不上返回 `409`，原锁片不变。锁定成功后可继续改选其它镜头。
- **更正优先**：场记 `PUT` 道具记录永远保存（即便让整场无解），该镜原有锁片保留，剪辑师仍可 `DELETE` 解锁；解锁后整场会重算。
- 删除镜头会把它后面的镜头位置前移；删除镜头/素材会连带删除其锁片与记录。

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/scene` | 整场：道具、镜头/素材/记录、已锁素材、一套完整选法与失败原因 |
| PUT | `/api/scene` | 改场名 |
| DELETE | `/api/scene` | 清空重来 |
| POST/PATCH/DELETE | `/api/props`, `/api/props/{id}` | 道具（改名即时反映到记录里） |
| POST/PATCH/DELETE | `/api/shots`, `/api/shots/{id}` | 镜头（自动 `镜头 N`） |
| POST/PATCH/DELETE | `/api/shots/{sid}/takes`, `.../takes/{tid}` | 素材（自动 `1A`、`1B`；可在创建时带 `props`） |
| PUT/DELETE | `/api/shots/{sid}/takes/{tid}/props/{pid}` | 逐条更正/清除道具记录 |
| POST | `/api/shots/{sid}/lock` | 锁定或改选素材（`{"take_id": N}`） |
| DELETE | `/api/shots/{sid}/lock` | 解锁 |

`GET /api/scene` 的 `plan` 结构：

```json
{
  "feasible": true,
  "locked_takes": [ ... ],
  "selection": [ {"shot_position": 1, "take_label": "1A", "head_states": {...}, "tail_states": {...}} ],
  "reasons": []
}
```

无解时 `feasible=false`、`selection=null`，`reasons` 逐条给出 `code`（如 `CUT_STATE_MISMATCH`、`WITHIN_TAKE_INCONSISTENT`、`SHOT_WITHOUT_TAKES`、`NO_SUPPORTING_TAKE`）、接点位置、道具名与两侧状态。

## 测试

```bash
pip install -r requirements-dev.txt
pytest
```

- `tests/test_api.py`：接口级行为（上限、空白状态、单条/接点规则、锁/改选/退回、更正保留锁片、删除重排、重置、校验）。
- `tests/test_solver_properties.py`：3000 组随机场景与暴力穷举对照，验证求解器不会误报有解/无解。

## 记一笔 / 留一笔的取舍

- 空白与「没记录」在判定上等价；API 输出用 `recorded` 区分是否显式存过行。
- 同一件道具在一条素材里只允许一条记录（模型校验拒绝重复 `prop_id`）。
- 道具改名不改记录指向（记录挂在 `prop_id` 上），输出里用新名字展示。
