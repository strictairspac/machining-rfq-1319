# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET/POST | /v1/effect | 两版对比：baseline_generation、treatment_generation（别名 baseline/treatment、old_generation/new_generation、old/new；也接受单字段 generation，取其父代为基线；均缺省时对比当前发布与其父代）。兼容路径 /v1/catalog-effect、/v1/catalog/effect、/v1/effect-comparison、/v1/catalog-comparison、/v1/compare、/v1/comparison、/v1/measurements/effect、/v1/measurements/compare |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 目录效果对比 `/v1/effect`

采购主管决定新版外协目录是否保留时使用。对比的两个参数是两个**已发布代次**（`releases.generation`），反馈在曝光时就按 `impressions.generation` 归属，发布切换或回滚只会追加新代次并移动 `live` 指针，因此一次对比在单个只读事务内固定两个代次的快照，不会混用两版反馈。

计数口径（与旧的 `/v1/measurements` 中非空候选分母不同）：

- 一次询价 = 一条去重后的曝光（`impressions` 主键）。同一曝光的反馈重试由主键与幂等登记去重，不重复计入。
- 空候选结果（`ids` 为空数组）仍是一次询价，记为未选中，留在分母。
- 没有 `selected` 反馈的曝光（无反馈、仅 opened/rejected 等）也是未选中询价，留在分母。
- 选中 = 该曝光至少有一条 `event=selected` 的反馈，按曝光去重。

响应顶层给出三个结论数字：`lift`（选中率提升，小数；另有 `selection_rate_lift`、`improvement`、`提升` 等别名）、`participants`/`participant_count`/`参与人数`（两版出现过的不同询价员并集）、`exposures`/`exposure_count`/`曝光数`（两版去重曝光总数；`baseline_exposures`、`treatment_exposures` 与 `baseline`、`treatment` 块给出分版明细）。

提升被精确拆成两部分（`decomposition`）：

- `catalog_effect`：目录本身的效果。只在两版都出现的重叠询价员上计算，并用其旧版曝光结构加权 `Σ (n0a/N0O)·(r1a−r0a)`。
- `composition_effect`：询价员构成的影响，等于 `mix_effect`（重叠人员两版曝光份额迁移 `Σ r1a·(n1a/N1O−n0a/N0O)`）加 `cohort_effect`（试用覆盖差异 `(R1−R1O)−(R0−R0O)`）。
- 恒等式 `lift = catalog_effect + composition_effect`，`identity_residual` 为舍入残差；`officers` 列出每位询价员分版的曝光、选中、空候选、率、份额与贡献。

性能口径：5000 次曝光数据集上，20 个对比请求并发时单次对比端到端耗时不超过 200 毫秒；聚合全部由 `(generation, actor)` 与 `responses` 主键上的集合式 SQL 完成，读路径不加载/校验全部曝光 JSON。

```sh
curl -sS -H "Authorization: Bearer $CATALOG_PUBLISHER_TOKEN" \
  "http://127.0.0.1:19808/v1/effect?baseline_generation=1&treatment_generation=2"
python3 -m app --db data/example.sqlite3 --role publisher effect 1 2
```
