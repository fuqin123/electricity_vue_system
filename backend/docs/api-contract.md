# 接口契约（API Contract）

> 版本：v1.7.4 ｜ 最后更新：2026-11-11
>
> **本文件是前后端的唯一约定。** 前端已按本契约预留好取数层
> （`frontend/packages/shared/src/api/index.ts`），
> 只要后端返回结构与此一致，前端渲染代码**一行都不用改**。
>
> ⚠ 修改契约时必须**同时更新三处**，否则会出现隐性错配：
> ① 本文件 ② `frontend/packages/shared/src/types.ts` ③ `docs/openapi.yaml`

---

## 〇、v1.2.2 实现状态（先看这个）

> v1.2.2 新增：`GET /api/energy/range`（时间段查询，见 2.4）；
> `/api/energy/hourly` 支持 `from`/`to` 区间与分页；
> 采集节奏改为**每小时一次**（`collect.cadence = hourly`），差值区间严格 1 小时。

## 〇·补、v1.2.1 实现状态

| 接口 | 状态 | 说明 |
| :--- | :--- | :--- |
| `GET /healthz` | ✅ 已实现 | 健康探测 |
| `GET /api/energy/overview` | ✅ 已实现 | 大屏总览（`EnergySnapshot` 同构） |
| `GET /api/energy/line/{code}` | ✅ 已实现 | 单线详情（`LineData` 同构，含 daily30 / monthly12 / yearly5 供年/月/日/时切换） |
| `GET /api/energy/hourly` | ✅ 已实现 | 小时用量明细（支持 `date` / `line` / `meter` / `kind`） |
| `GET /api/energy/meters` | ✅ 已实现 | 计量点台账 + 最近读数 + 今日用量 |
| `GET /api/energy/collect-logs` | ✅ 已实现 | 采集日志 |
| `GET /api/energy/collect-summary` | ✅ 已实现 | 24 小时采集汇总（巡检卡片用，非前端契约字段） |
| `GET /api/energy/period-summary` | ✅ 已实现 | 日 / 月 / 年总计（读 `eep_period_summary`，后台同源） |
| `GET /api/energy/production` | ✅ 已实现 | 产量采集尚未改造：**如实返回 null + available=false**（不是 501，不是 0） |
| `GET/POST/PUT/DELETE /api/admin/gateways*` `meters*` | ✅ v1.2.1 已实现 | 网关 / 计量点后台增删改；`POST …/{id}/test` 连接测试与试采（返回**真实读数**） |
| `GET /api/admin/overview` `lines` `quality` `collect-logs` | ✅ v1.2.1 已实现 | 后台看板 / 产线主数据 / 数据质量 / 采集日志 |
| `GET /api/admin/alarms` `POST /api/admin/alarms/{id}/ack` | ✅ v1.5.4 已实现 | 告警列表与确认，读 `energy_alarm` 表（由告警引擎生成） |
| `GET /api/admin/readings` | ✅ v1.6.0 增补 | 原始累计读数；每行带「上一小时差值」`hourUsage` 与状态 |
| `GET/PUT/DELETE /api/admin/standard-units` | ✅ v1.7.0 已实现 | 标准单耗（产线 + 瓶型容量，电/水/汽三列），支持筛选/新增/修改/删除 |
| `GET/PUT /api/admin/energy-prices` | ✅ v1.7.0 已实现 | 能源单价（电价/水价/汽价），底层同 `system_param` |
| `GET /api/energy/meter-categories` | ✅ v1.5.2 已实现；v1.7.4 增补绑定树 | 车间 → 用能类型 → 设备三级树；v1.7.4 起该能源配置绑定时按绑定树输出，未配置时按原始台账兜底 |
| `GET /api/admin/meter-bindings/tree` + 绑定树 CRUD | ✅ v1.7.4 已实现 | 车间 / 类型 / 设备三层可编辑；右侧按设备勾选计量点，只影响查询口径 |
| `/api/admin/*` 其余（系统管理、操作/登录日志、报表） | ⬜ 未实现 | 前端这些域暂走演示数据（`dataConfig.mockOnly`）；**告警已移出该清单，不再有演示数据** |

> ⚠ v1.2.1 修复：admin 组接口曾误挂在 `/api/energy/admin/*` 下导致前端 404（B-404），
> 现已按本契约挂到 **`/api/admin/*`**；旧地址 `/api/energy/admin/*` 兼容保留但不再推荐。

**产量口径（v1.2.1 起为 null，前端切 `mode: 'api'` 前必读）**

1. **产量相关字段一律为 null / 0**：产量数值（`output`、`today.output`、`monthly12[].output` 等）
   在数据源未接入期间一律为 **null**（界面显示 `--`），`unitKwh` 为 null，`plan` / `rate` 为 0。
   后端不采集产量，也不拿电量反推产量。null 表示「还没接数据」，0 会表示「确实没产出」—— 两者不能混。
   真实产量经 `ingest_production` 写入后，接口自动恢复数值口径（`source != demo` 即视为真实）。
2. **水 / 汽的 `today`、`yesterday` 可能为 `null`**（未知 ≠ 0）。
   `types.ts` 中 `UtilityMetric.today / yesterday` 与 `LineData.today.kwh` 等字段类型
   已放宽为 `number | null`，前端按 `--` 显示，不把「还没采到」显示成「用了 0」。
   同理 `HourPoint.kwh` 已经是 `number | null`。

---

## 〇·补二、v1.2.3 趋势序列约定（顺序 + 空值）★ 前端渲染必读

适用字段：`daily30` / `monthly12` / `yearly5`（`/api/energy/overview`、`/api/energy/line/{code}`、
`/api/admin/overview` 三处同构），元素类型为 `TrendPoint`。

1. **顺序一律时间正序**：数组第 0 项最旧、**末项是当前周期**（今天 / 当月 / 今年）。
   X 轴直接按数组顺序铺开即可，**前端不要再 `reverse()`** —— 顺序由接口层定死（ADR-018）。
   需要「上一期」做同比时按下标取（如 `yearly5[length-2]` = 去年）。
2. **`kwh` 可空**：`TrendPoint.kwh: number | null`。该周期**没有任何可信小时差值**时为 `null`
   （不是 0），前端渲染成留空 / `--`。
   ⚠ 类型曾误声明为 `number`，导致 `x.kwh.toFixed()` 通过编译却在运行时抛异常，
   **整张趋势图不渲染**；把 `null` 兜成 0 又会画出「用量暴跌到零」的假曲线（B-513）。
   折线必须 `connectNulls: false`，不许拿两端凑中间没采集的那段。
3. **`output` 可空**：产量未接入期间恒为 `null`（见上文「产量口径」），接入后自动恢复数值口径。
4. **显示单位由前端按维度决定，且必须与图例同源**：
   后端只给原始 `kWh` / `瓶`，缩放与单位文案在
   `apps/screen/src/charts/index.ts` 的 `OVERVIEW_TREND` / `LINE_TREND` 里成对定义，
   图表与图例都读这一份（B-514 的教训：除数写在图表、单位写在模板，两边会漂）。

---

## 〇·补六、v1.5.1 字段命名约定 ★ 改字段名必读

**接口层对「认不出来的字段」是静默丢弃的**（`_apply()` 拿字段名在模型白名单里找不到就跳过），
不报错、不告警、照样返回 200/201。现场只能看到「那一格是空的」，或者更糟 ——
字段被**默认值顶掉**（B-535：网关 `ip` 丢失；同源的 `factor` 丢失使倍率恒为 1）。

因此下面这两条别名表是**必须与前端契约逐字对齐**的，改字段名要三处一起改
（前端提交名 / 别名表 / 模型字段名）：

| 前端提交（`types.ts`） | 模型字段 | 说明 |
| :--- | :--- | :--- |
| 网关 `ip` | `host` | ⚠ 名字不同，**必须走别名**。漏了它 IP 写不进去 |
| 网关 `baseUrl` / `timeoutMs` / `intervalSeconds` | `base_url` / `timeout_ms` / `interval_seconds` | camelCase → snake_case |
| 计量点 `factor` | `scale` | ⚠ 名字不同，**必须走别名**。漏了它倍率被默认值 1 顶掉 |
| 计量点 `dataType` / `byteOrder` | `data_type` / `byte_order` | ⚠ 名字不同，**必须走别名**（v1.5.3）。漏了它水表仍按 32 位整数解 |
| 计量点 `funcCode` / `wordOrder` / `urlPath` / `valuePath` / `timePath` / `maxHourly` / `assetNo` / `installDate` | 对应 snake_case | 同上 |
| 计量点 `kind` / `scope` / `role` / `lineCode` / `gatewayId` | 由 `_save_meter` 直接读 `data` | 不走 `_apply`，但**改名字要同时改 `_save_meter`** |

**机器可查的兜底**：`api.assert_alias_covers_frontend()` 会把前端契约里所有字段
逐个对一遍别名表，`AppConfig.ready()` 在应用启动时调用 —— 有漂移就直接写进启动日志。
新增前端字段后，`FRONTEND_GATEWAY_KEYS` / `FRONTEND_METER_KEYS` 也要同步补上。

**可空字段的空值**：表单没填时前端给的是空串 `""`，跨层必须转成 `NULL` 再入库
（`DateField` 遇到 `""` 会抛 `ValidationError`；数值字段会被当成非法值）。
接口层对这类校验失败一律返回 **400 + 逐字段原因**，不漏成 500（B-536）。

---

## 〇·补五、v1.5.0 新增接口：读取当前值（**只读，不落库**）

### `POST /api/admin/meters/{id}/current` ★ 读取某个计量点的当前值

请求体（可空；两个字段都可省，省略即用后端配置）：

```jsonc
{
  "timeoutMs": 800,     // 单次读写超时，后端裁剪到 200—10000ms
  "retryTimes": 2       // 失败后的额外重试次数，裁剪到 0—5（总尝试 = retryTimes + 1）
}
```

响应（`MeterCurrentResult`，前端类型同名）：

```jsonc
{
  "meterId": 4, "meter": "E-A4-01", "name": "四线 生产线电表",
  "category": "电", "lineCode": "W301",
  "gatewayCode": "GW-TASHI", "gatewayName": "一期配电房塔石",
  "protocol": "Modbus RTU over TCP",
  "address": "10.112.66.133:8890 / 从站 11 / 寄存器 1000×2",
  "unit": "kWh", "factor": 0.1, "enabled": true,

  "ok": true,
  "value": 639024.4,                 // 读不到是 null，**不是 0**
  "raw": "slave=11 addr=1000 regs=0061 81e4",
  "error": "",
  "extra": { "raw_int": 6390244, "slave": 11, "register": 1000 },
  "attempts": 1,                     // 本次实际尝试次数（>1 说明靠重试拿到了值）
  "at": "2026-10-09 15:58:40",
  "durationMs": 541,

  "timeoutMs": 800, "retryTimes": 2, // 本次**生效**的参数（可能来自请求覆盖或后端默认）
  "persisted": false,                // 恒为 false
  "note": "本次读取只发往现场设备一次，不写数据库、不写任何日志，也不更新点位的最近读数"
}
```

**调用方必须知道的四条：**

1. **不落库。** 不写 `energy_raw`、不更新 `energy_meter` 的
   `last_value / last_at / last_ok / last_error`、不写采集日志。
   `last_*` 是链路健康信号（列表页的「在线 / 离线 / 故障」就靠它），
   「看一眼当前值」不能把它刷成刚刚成功，否则断讯的表会被人工「治好」。
2. **与 `POST /api/admin/meters/{id}/test` 的分工**：那是「试采」，会更新 `last_*`，
   用于调参后确认配置；本接口用于**只看一眼、不留痕**。需要留痕就用试采，别改这里的语义。
3. **失败**（网络不通 / 从站号写错 / 寄存器地址写错）一律返回 **HTTP 200 + `ok:false`**，
   失败原因在 `error` 里 —— 这是排障接口，不该把 500 抛给界面。
   点位不存在才是 404。
4. **停用的点位也允许读取**：响应里 `enabled:false` 提示调用方。
   手动读取不受启用状态限制（排障本来就要读停用的表），但后台采集任务不会采它。

超时预算 = `timeoutMs × (1 + retryTimes)`，最坏 10000 × 6 = 60s，与采集侧口径一致。

## 〇·补四、v1.4.4 行为变更（两处，都影响「看到什么」）

### 1) `GET /api/energy/range` 的 hour 粒度**只到最后一个已结算整点**

小时用量的定义是 `usage(H) = read(H+1:00) − read(H:00)` —— **当前这个小时要到下个整点
采到端点读数才算得出来**，`energy_hourly` 也从不写未结束的小时。
所以 `granularity=hour` 时，区间终点落在当前小时也**不会**返回当前小时的桶：

| 请求 | 之前 | 现在 |
| :--- | :--- | :--- |
| `from=2026-10-09 00:00&to=2026-10-09 15:00`（当时 15:18） | 16 个桶，末桶 `10-09 15` 恒为 `missing` | 15 个桶，末桶 `10-09 14`，`quality=ok` |

⚠ 调用方**不要**因此以为区间被截断了：`from` / `to` 原样回显在 `fromHour` / `toHour`，
只是「能算出来的时段」少最后一个。前端默认区间与快捷区间已同步把终点取到已结算整点。

`granularity=day` / `month` 不受影响；`/api/energy/dashboard` 不受影响
（它的桶是「截至此刻的累计」，当前时段留空是刻意的）。

### 2) 网关「在线」判定改为**随采集节奏自适应 + 心跳取并集**（v1.4.4 定阈值，v1.5.1 补心跳源）

`/api/admin/gateways` 的 `status` 与 `/api/admin/overview` 的 `kpi.onlineGateways`
共用同一套判定（`_online_gateway_ids()` 单出口；此前一个判 5 分钟、一个判「有过任意一条日志」，
同一指标两个答案）：

| 采集节奏 | 阈值 |
| :--- | :--- |
| `hourly`（现场默认） | `(hourly_offset_seconds + 3600) / 60 × 1.5` → **91 分钟**（v1.5.1 起随 offset 走，不再写死 90） |
| `minute` | `max(5 分钟, 3 × interval_seconds)` |
| 显式配置 | `collect.gateway_offline_minutes`（分钟，优先于上表） |

**心跳来源（v1.5.1 补源，v1.5.2 加证据）**：以下三类「证明它通」的信号**取较新者** ——

| 来源 | 说明 |
| :--- | :--- |
| 网关级 | `energy_collect_log` 里该网关**最近一条读成功**的记录（`ok_count > 0`）。⚠ v1.5.2 起**整轮全失败（`ok_count = 0`）不再算心跳** —— 日志是「我们试过」，不是「设备应了」 |
| 点位级 | 该网关下 `last_ok=True` 的计量点位里 `last_at` 的最大值 |
| 网关自身 | `energy_gateway.last_ok_at`（v1.5.2：后台点「测试连接」成功时写入） |

⚠ 只看采集日志会出现「**测试连接成功、列表仍显示离线**」——新网关刚建或刚手动试采成功时，
采集日志里还没有它的记录（B-537）。并点位心跳就是为了覆盖这条人工路径。

⚠ 点位级心跳**只认 `last_ok=True`**：试采失败分支同样会更新 `last_at`，
拿它当心跳等于「失败也算在线」，比漏判更危险。

**失败证据（v1.5.2，B-542）**：只有「通」的证据而没有任何「不通」的证据时，一个曾经通过、
如今连不上的网关会一直显示在线。因此判定升级为**最新证据优先**：

```
在线 = 心跳新鲜（见上表阈值） 且 不存在比心跳更新的失败证据
```

失败证据 = `max(energy_gateway.last_fail_at, 整轮采集全失败的最近日志时间)`。
单一入口 `gateway_is_online()`，列表页与数据中心共用。

⚠ 阈值必须 > 最坏一跳：hourly 下从「本次采样时刻」到「下一轮采集写日志」最坏约
`offset + 3600` s，所以倍率取 1.5 而不是「1 个周期 + 30 分钟」的固定值。

⚠ 现场节奏是每小时一次，心跳间隔天然就是 60 分钟 —— 按分钟级直觉设 5 分钟会让
网关在约 92% 的时间里显示「离线」。

## 〇·补三、v1.4.0 新增接口与参数升级 ★ 后台数据视图必读

### 1) `from` / `to` 升级为**小时精度**（影响 3 个接口）

`/api/energy/range`、`/api/energy/dashboard`、`/api/admin/readings` 的时间端点统一为：

| 写法 | 含义 |
| :--- | :--- |
| `2026-09-24` | 对 `date=` 查询是**生产日开始日**；对 `from/to` 是绝对时间 `00:00` |
| `2026-09-24 08` / `2026-09-24T08` | 该整点 |
| `2026-09-24 08:37` | 规范到 `08:00`（本项目最小时间桶 = 1 小时） |

⚠ 格式无法解析时接口返回 400 并写明期望格式，**不静默回退到「今天」** ——
静默回退会让用户以为筛选生效了，实际看的是另一段时间。
小时端点只在 `granularity=hour` 时生效；`day` / `month` 的桶按**生产日**归集，端点规范到生产日/生产月边界。

### 2) `GET /api/energy/dashboard` ★ 数据中心主数据

参数：`from` / `to`（小时精度，缺省当前生产日 06:00 → 当前整点）、`granularity`（`hour` | `day`）、`line`（可选，如 W103）。

```json
{
  "from": "2026-09-24 06:00", "to": "2026-09-24 15:00",
  "granularity": "hour", "labels": ["09-24 00:00", "..."], "bucketCount": 16,
  "energies": {
    "electric": { "unit": "kWh", "values": [305.9, null], "cumulative": [305.9, 305.9],
                  "cumulativeCovered": [1, 1], "outputCumulative": [null], "unitCumulative": [null],
                  "perLineAvailable": true },
    "water": { "unit": "t", "...": "..." }, "steam": { "unit": "t", "...": "..." }
  },
  "cost": { "available": false, "values": [null], "cumulative": [null],
            "perCase": [null], "perCaseCumulative": [null],
            "standardPerCase": null,
            "blockers": ["成本参数未标定：电价、工业水价", "产量数据源未接入，折不出箱数"] },
  "productionAvailable": false,
  "dayStartHour": 6,
  "totals": { "kwh": 4194.1, "waterT": null, "steamT": 2.22, "output": null,
              "costYuan": null, "perCaseCost": null }
}
```

**读法（三条都不能含糊）**

- `cumulative` 是**跳过缺数格的部分和**，`cumulativeCovered[i]` 说「累加到第 i 格吃进了几格可信数据」。
  界面必须显示覆盖度（`已覆盖 N/M 个时段`），否则中断过采集的区间会被当成完整区间。
- `cost.available=false` 时 `values / perCase / perCaseCumulative` 全为 `null`，界面**必须把
  `cost.blockers` 摊开显示**。单价或箱规任一项未标定 → 费用为 `null`，**绝不按 0 计入**
  （少算一项会得到偏小但看起来正常的费用，与 B-302 / B-505 同类）。
- `standardPerCase` 为 `null` = 未标定，**不画基准虚线**；画成 0 等于宣称「标准是 0 元/箱」。
- 选 `line=W103` 时 `energies.water/steam` 的 `perLineAvailable=false` 且序列全 `null`：
  水与汽只有车间总表。界面据此**禁用勾选**，不要画一条全零线（零会被读成「这条线没用过水」）。

### 3) `GET/PUT /api/admin/params` 系统参数（成本算料的唯一真值来源）

```json
{ "list": [ { "id": 3, "key": "price.electric", "name": "电价", "value": 0.65,
              "valueText": "0.65", "unit": "元/kWh", "group": "成本参数",
              "remark": "综合电价", "updatedAt": "...", "updatedBy": "admin" } ],
  "total": 5, "page": 1, "pageSize": 20 }
```

`PUT /api/admin/params/{id}` body `{"value": 0.72, "remark": "..."}`；
`value: null` 表示**主动清空 = 未标定**（与填 0 含义不同）。参数键不可改（键是代码取值凭据），
新增键走 `python manage.py seed_params`。默认登记五项：
`price.electric` / `price.water` / `price.steam` / `package.bottles_per_case` / `cost.standard_per_case`。
其中 `price.*` 归入「能源价格」组，由「能源配置管理 → 能源单价」页维护；**系统参数列表默认不返回该组**，
避免同一价格有两个修改入口。

数据质量参数（v1.7.1，`group=数据质量`）：

| 键 | 默认 | 单位 | 说明 |
| :--- | :--- | :--- | :--- |
| `data_quality.review_hour` | 11 | 时 | 每天异常时段复核时刻，可含小数（11.5=11:30） |
| `data_quality.deviation_minutes` | 10 | 分钟 | 端点/区间时长允许偏差；范围内视为正常，超出仍保留数值并生成复核告警 |
| `data_quality.min_hourly_cases` | 0 | 标箱 | 小时单箱统计下限（v1.8.8）：低于该值的小时不参与单耗统计（防停产时电眼误触发）；0 = 不启用 |

### 3.4.1) 飞书通知（v1.9.0）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET/PUT` | `/api/admin/feishu-config` | 飞书应用 ID / 密钥 / 群聊 ID / 开关 / 电水汽阈值（单例）；GET 不回传密钥明文，只给 `hasSecret` |
| `POST` | `/api/admin/feishu-test` | 发送测试卡片，验证应用与群聊配置 |
| `GET/POST` | `/api/admin/energy-users` | 通知联系人列表 / 新增（绑定产线 + 飞书 open_id） |
| `PUT/DELETE` | `/api/admin/energy-users/<id>` | 修改 / 删除联系人 |
| `GET` | `/api/admin/feishu-alert-logs` | 飞书通知发送记录（最近 500 条，分页） |

异常规则：采集容器每 5 分钟执行 `check_feishu_alerts`，检查上一个整点小时；
产线无产量且用电超阈值（水 / 汽按全车间）时发送飞书卡片并 @ 该线负责人。
卡片按钮回传由 `eep-feishu` 容器通过 `lark-oapi` 长连接处理。

### 3.5) `GET/PUT/DELETE /api/admin/standard-units` 标准单耗（v1.7.0）

按「产线 + 瓶型容量」维护，一行包含电/水/汽三列；单位统一为「能源单位 / 千瓶」。

`GET` 支持 `workshop`（车间编码）/ `line`（产线编码）/ `capacity`（瓶型容量模糊）筛选：

```jsonc
{
  "workshops": [{ "code": "WS-CARB", "name": "碳水车间" }],
  "lines": [{ "code": "W103", "name": "一线", "workshop": "碳水车间",
              "workshopCode": "WS-CARB", "product": "冰红茶 500ml", "capacity": "500ml" }],
  "energies": [{ "code": "ELECTRIC", "name": "电", "unit": "kWh", "perUnit": "kWh/千瓶" }],
  "rows": [{
    "key": "W103|500ml",
    "line": "W103", "lineName": "一线", "workshop": "碳水车间", "workshopCode": "WS-CARB",
    "bottleCapacity": "500ml",
    "values": { "ELECTRIC": 8.5, "WATER": 2.1, "STEAM": 0.15 },
    "remark": "考核值", "updatedAt": "...", "updatedBy": "admin"
  }]
}
```

`PUT` 单行新增/修改：

```json
{ "line": "W103", "bottleCapacity": "500ml",
  "values": { "ELECTRIC": 8.5, "WATER": null, "STEAM": 0.15 }, "remark": "" }
```

`DELETE /api/admin/standard-units?line=W103&capacity=500ml` 删除该产线+瓶型的整组三行。
`value` 为空 / null 表示未标定；0 可保存但界面显示 `-`，且不参与目标线计算。

### 3.6) `GET/PUT /api/admin/energy-prices` 能源单价（v1.7.0）

`GET` 返回三项：

```json
{ "items": [
  { "key": "price.electric", "name": "电价", "value": 0.65, "unit": "元/kWh", "group": "能源价格" },
  { "key": "price.water", "name": "工业水价", "value": 4.5, "unit": "元/t", "group": "能源价格" },
  { "key": "price.steam", "name": "蒸汽单价", "value": 260, "unit": "元/t", "group": "能源价格" }
] }
```

`PUT` body：`{ "items": [{ "key": "price.electric", "value": 0.72 }, ...] }`；
只接受这三个键，空 / null = 未标定，负数返回 400。底层仍是 `system_param` 的同一条记录，
成本折算读取的也是同一份，不会出现两套价格。

### 4) `GET /api/admin/readings` 仪表原始读数查询

参数：`from` / `to`（小时精度）、`gateway`（id 或编码）、`meter`（id 或编码）、
`line`、`energy`（`ELECTRIC`/`WATER`/`STEAM`）、`ok`（`1` 只看成功 / `0` 只看失败）、
`page` / `pageSize`（默认 50，上限 500）。

```json
{ "list": [ { "id": 1, "collectTime": "2026-09-24 14:04:04", "meter": "E-A4-01",
              "meterName": "四线 生产线电表", "gateway": "一期配电房塔石", "gatewayId": 1,
              "line": "W301", "lineName": "四线", "energy": "ELECTRIC", "energyName": "电",
              "reading": 635929.0, "unit": "kWh", "ok": true,
              "raw": "slave=11 addr=1000 regs=0061 08fa", "error": "",
              "hourUsage": 30.0, "hourQuality": "ok", "hourStatus": "ok",
              "hourStartAt": "2026-09-24 14:04:04", "hourEndAt": "2026-09-24 15:04:04",
              "hourNote": "" } ],
  "total": 98, "page": 1, "pageSize": 50, "from": "...", "to": "..." }
```

与 `/api/energy/hourly` 的分工：那边是**差分后的用量**，这边是**读数本身 + 原始报文**，
排查倍率 / 字序 / 断讯从这页开始。`reading` 为 `null` = 这次没读到（不是 0；
0 会被差值当成真实读数，B-502 的源头就在这张表）。

`hourUsage`（v1.6.0）是**以该读数为终点**结算出的上一小时差值：用
`EnergyHourly.end_at == collectTime` 精确认领，不在接口里用相邻原始读数现减。
无匹配行时 `hourUsage = null`，`hourStatus` 区分 `pending`（最新读数尚未结算）与
`not_boundary`（不在整点 ±20 分钟窗口）；匹配到质量异常时照给 `hourQuality`，
`consumption = null` 的行显示 `--`，任何情况都不补 0。

> v1.7.3 说明：`energy_raw` 新增内部字段 `slot_boundary`（读数所属采样槽），
> 用于「只补缺失点位」和按槽取端点。本接口的响应结构不变；`hourUsage` 的归属
> 仍由 `EnergyHourly.end_at` 决定。若现场需要按槽排查，直接在库里看
> `energy_raw.slot_boundary` 即可（旧数据为 NULL）。

---

## 〇·补四、v1.4.1 大屏与后台**逐格对齐** ★ 数字核对必读

现场反馈「大屏和后台对不上」，逐格比对后修掉四处，其中三处落在接口上：

### 1) 快照新增 `ongoingHour` / `dayClosed`，`currentHour` 语义收窄

`GET /api/energy/overview` 的 `workshop` 增加两个字段：

| 字段 | 含义 | 查今天 | 查历史日（`?date=2026-09-27`） |
| :--- | :--- | :--- | :--- |
| `currentHour` | **生产日序号锚点**（0 = 06:00）：小时表从这一格往上排 | 当前生产日序号 | 固定 23 |
| `ongoingHour` | **真正还没结束的生产日序号**；「进行中」状态只能由它推出 | 当前生产日序号 | `null` |
| `dayClosed` | 查看的是已经过完的一天 | 字段不出现 | `true` |

⚠ 历史日的第 23 小时**绝不能**再走「进行中」的实时窗口（B-522）：
接口为表达「整天都结束了」把 as-of 造成那天 23:59:59，因此
`day == now.date()` 在历史日恒真 —— 谁用它判「今天」，谁就把 23 点当进行中。
实时窗口一度还只写了时间下界，结果一格装下从那天 23:04 到现在的全部用量
（实测一线 85 kWh / 真值 8.1，三线 3285 / 真值 343.1），日累计一起虚高。
现在 `hourly_cells(..., closed=True)` 让 24 小时全部按聚合表结算。

同类：查历史日时水/汽的 `utility.{water,steam}.rateNow` 由 `0.0` 改为 **`null`**
（0 的含义是「此刻没有流量」，与「不知道」相反）。前端必须走空值分支。

### 2) 电量小数口径统一为**一律 1 位小数**

`round_kwh()` 不再对 ≥20 kWh 取整。旧规则让大屏写「25」、后台写「24.8」，
几乎每行都差 0.x，属于**接口精度不一致**（B-524）：同一份数据跨界面展示时，
精度属于契约，不属于版面。前端对应新增 `dec1()`（整数不带尾随 `.0`）。

| 值 | 旧 | 新 |
| :--- | :--- | :--- |
| 7.8 | 7.8 | 7.8 |
| 24.8 | **25** | 24.8 |
| 3285.0 | 3285 | 3285 |

### 3) 周期汇总窗口 = **昨天 + 今天**（否则大屏的日/月/年永远偏小）

`collect --aggregate`（以及 `collect_loop`）统一调 `summary.refresh_rollups(now)`。
昨天 23 点的差值要等**今天 00:04** 的跨日边界读数才算得出来，那一刻
`now.date()` 已经是今天，只刷今天的日汇总就会让每一天永远少最后一个小时
（实测 09-25/26/27 的 `covered_count` 恒为 23、日合计 377.4 对不上小时表的 385.5），
而月 / 年按日行累加，三个尺度一起偏小 —— 大屏读汇总表、后台读小时表，就永远差一格（B-523）。

**验收口径（唯一能同时兜住这三条的检查）**：对任意一天，
`GET /api/energy/overview?date=D` 里每条产线 24 小时的 `kwh`，
必须与 `GET /api/energy/range?granularity=hour&scope=all&from=D 00&to=D 23`
对应线别序列**逐格相等**（含小数位），日累计同样相等。v1.4.1 已把这个断言写成单元测试
（`ClosedDaySnapshotTests.test_大屏与后台逐格相等`）。

---

## 〇·补五、v1.4.2 周期取数规则：当期现算、往期读汇总表 ★ 数字核对必读

日 / 月 / 年汇总从「每小时重刷」改为**每天 06:30 结算一次**（`summarize --rollup`，
计划任务 `EEP-Rollup`；v1.6.0 起按生产日 06:00 结束）。配套一条取数规则，写在一个地方、两个界面共用：

> **`summary.is_open_period(dim, key, now)` —— 包含「当前生产日」的那个周期不算结束，
> 一律直接从 `energy_hourly` 现算；已结束的周期才读 `energy_daily` / `monthly` / `yearly`。**

| 界面上的位置 | 数据来源 | 更新时机 |
| :--- | :--- | :--- |
| 当前生产日累计、当前小时 | 小时表 + 实时读数 | 每个整点 |
| 近 30 日的**当前生产日那一根**、本月 / 本年累计 | 小时表现算（不查汇总表） | 每个整点 |
| 近 30 日的**上一个生产日那一根** | 汇总表行**完整**时读表；行缺失或 `covered_count < expected_count` 时**也退回现算** | 每个整点（B-528） |
| 近 30 日的历史各根、近 12 月中已结束的各根 | 汇总表 | 每天 06:30 |
| 后台「用量查询」按天 / 按月 | 同一函数 `period_rows()` → 与大屏一格不差 | 同上 |

三条推论，排查时用得上：

1. **汇总表当前生产日的行不可信，也不该被读**（它记的是 06:30 那一刻的状态）。
   有人手工把今天的日行改成 999，大屏与后台的当期数字**都不会变** —— 这是设计如此，
   不是缓存问题（单测 `OpenPeriodRollupTests` 锁的就是这一条）。
2. **`EEP-Rollup` 停掉不会报错**，只会让「近 30 日 / 近 12 月」停在最后一次结算那天，
   当期数字照常在动 —— 症状非常像「只有旧数据坏了」。巡检看
   `backend/logs/rollup-task.log` 最后一行的日期。
3. 采集侧（`collect --aggregate` / `collect_loop`）**不再刷汇总**；需要时显式加
   `collect ... --summarize`，或直接跑 `summarize`。
4. 「今天 / 昨天」以外的周期**不做现算回退** —— 回退一次要扫小时表，把它限在两个周期内，
   `daily30` 这类长序列的成本才不会涨。副作用是好的：`EEP-Rollup` 忘记注册或跑失败时，
   最近两天的数字仍然正确，只是多扫一次小时表；再早的日子才会停在最后一次结算。

---

## 〇·补七、v1.5.2 变更（多车间层级 + 三级筛选 + 网关证据）★ 本次新增

### 1) 新增 `GET /api/energy/meter-categories` 计量点分类树

后台电 / 水 / 汽计量页的三级下拉（**车间 → 用能类型 → 设备**）就吃这棵树。

| 参数 | 说明 |
| :--- | :--- |
| `kind` | 可选，`elec` / `water` / `steam`；不传返回全部能源 |

```jsonc
{
  "tree": [
    {
      "workshop": "碳水车间", "workshopCode": "WS-CARB",
      "types": [
        {
          "usageType": "生产线用电",
          "devices": [
            { "code": "E-A1-01", "name": "一线生产线电表", "deviceName": "生产线",
              "nodeCode": "W103", "nodeName": "一线", "nodeType": "line",
              "lineCode": "W103", "kind": "elec", "unit": "kWh", "enabled": true }
          ]
        }
      ]
    }
  ],
  "count": 34
}
```

⚠ 字段名是 `workshop` / `workshopCode` / `usageType` / `devices`，
**不是** `code` / `name`。前端 `getMeterCategories()` 与 `getRange()` **同源**，
保证「下拉里能选到的」与「查询能查到的」永远是同一批点位。

### 2) `GET /api/energy/range` 新增三级筛选参数

| 参数 | 说明 |
| :--- | :--- |
| `workshop` | 车间编码，如 `WS-CARB`（含该车间下的产线与辅助单元） |
| `usage_type` | 用能类型，如 `生产线用电` |
| `device` | 设备名，如 `吹瓶机` / `冰水` / `高压` |
| `node` | 组织节点编码（产线 `W103` / 辅助单元 `AUX-CARB-AIR`） |

行为：
- 任一项给定 → 进入**焦点通道**，只返回一条序列（`key='focus'`），不再叠「车间合计 + 各线」；
- **能源类型非电**（`kind=water|steam`）也走焦点通道 —— 水 / 汽没有「各条产线」这种拆法，
  硬套常规分支会给水 / 汽页面返回**电的序列**；
- 焦点通道下 `totals.kwh` 对水 / 汽一律 `null`（量纲错误防护）。

⚠ **参数名驼峰与下划线都收**（B-539）：前端发 `usage_type`，手敲 / 脚本习惯 `usageType`。
只认一种会让另一种被**静默忽略**、口径静默退化（实测：`usageType` 被忽略时，
13 块表的结果会变成 31 块表的车间全量）。

⚠ 非法 `date`（如 `2026-13-99`）一律 **400 + 原因**，不静默回退到今天（B-537 / B-540）。

### 3) `GET /api/energy/range` 新增响应字段

| 字段 | 说明 |
| :--- | :--- |
| `coverage` | `{ total, covered, missing[] }`：本次查询应参与的计量点里，有几个真的出过数 |
| `meterCount` | 参与本次查询的计量点数 |

⚠ `coverage` 存在的理由：车间合计按「**全部表都有可信值才算数**」的口径，
缺一块表整条序列就是 `--`。这本身是对的（不返回偏小值），但界面只看到一条空线
会以为系统坏了 —— 用 `missing[]` 如实报出缺的是哪几块表。

### 4) `GET /api/admin/lines` 增加组织节点字段

| 字段 | 说明 |
| :--- | :--- |
| `nodeType` | `workshop` / `line` / `aux` |
| `parentCode` / `parentName` | 上级节点（产线 / 辅助单元指向所属车间；车间为 `null`） |
| `workshop` | 所属车间名称。⚠ **v1.5.2 起按 `parent` 实测**，此前写死 `"灌装车间"`（多车间下是错误标注） |

⚠ 该接口返回**全部**组织节点（含 `aux`），不做过滤。计量点的「所属节点」下拉就靠它 ——
辅机 / 调配 / 瓶胚的电表挂在 `aux` 节点上，若把 `aux` 过滤掉，现场新增点位时
**根本选不到归属**（B-541）。

⚠ 分页字段是 **`list`**（见 §1.4），不是 `items`。

### 5) `POST /api/admin/gateways/{id}/test` 结果**落库**

此前该接口纯只读，测试结果不留痕；现在按结果写证据（B-542）：

| 测试结果 | 写入 | 对状态的影响 |
| :--- | :--- | :--- |
| 至少 1 个点位读通 | `last_ok_at = now`，清空 `last_fail_at` | 立刻判**在线**（不必等下一轮采集） |
| 一个点位都没读通 | `last_fail_at = now` | 立刻判**离线**（推翻更早的成功） |
| 网关下没有启用中的点位 | **都不写** | 「没得测」≠「不通」，保持原状 |

新增响应 / 列表字段：

| 字段 | 位置 | 说明 |
| :--- | :--- | :--- |
| `lastFailure` | `/api/admin/gateways` 列表行 | 最近一次失败证据的时刻；界面用它解释「明明有心跳为什么判离线」 |

⚠ 只有**部分**点位读通仍算网关可达（设备是活的）—— 单点参数写错属于点位问题，
不该把整台网关判离线。

---

## 〇·补八、v1.5.3 变更（计量点寄存器数据类型）★ 换表 / 接入新表必读

### 1) `MeterPoint` 新增 `dataType` / `byteOrder`

| 字段 | 取值 | 说明 |
| :--- | :--- | :--- |
| `dataType` | `uint16` / `int16` / `uint32` / `int32` / `float32` / `float64` | 默认 `uint32`。决定拼出整数还是浮点，**以及要读几个寄存器** |
| `byteOrder` | `big` / `little` | 单个寄存器**内部**的字节顺序，默认 `big` |

`wordOrder` 语义不变（**寄存器之间**的顺序），两者组合出工业通用的四种排布：

| 排布 | `byteOrder` | `wordOrder` | 现场 |
| :--- | :--- | :--- | :--- |
| **ABCD** | big | big | ✔ 13 块电表 + 市政水表 |
| CDAB | big | little | |
| BADC | little | big | |
| DCBA | little | little | |

⚠ 现场并非所有表都是 32 位整数：**碳水市政水表 `W-CARB-CITY-1`
（`GW-WATER-CTY`、从站 5、起始地址 68）是 4 寄存器 IEEE754 double**。
按 `uint32` 拼出来是一个完全无关的大整数 —— 不报错，只是数字荒谬。

### 2) `registers` 降级为**只读推导值**

- 读取长度由 `dataType` 决定（16 位→1、32 位→2、64 位→4），
  响应里的 `registers` 恒等于该推导值。
- **提交时不要传 `registers`**：即便传了也会被后端按 `dataType` 覆盖。
  手填会让「配置的读取长度」与「按什么类型解码」脱钩，而脱钩不报错、只给错数。
- 强制点在模型 `EnergyMeter.save()`，因此 `seed_registry`、后台 admin
  与任何 ORM 直写路径都走同一条规则（不只在接口层）。

### 3) 未知数据类型一律 **400**，不静默存下

`dataType` 不在上表取值内时返回 `400 {"detail": "数据类型不支持：…"}`。
理由与 `unit` 一致：这类字段**不参与校验、只影响解码**，静默存下一个错误值的后果
是「点位能存进去、却永远读到一个离谱的数」，比直接报错难查得多。

### 4) 配置文件写法（`settings.yaml` 的 `meters[]`）

```yaml
- code: W-CARB-CITY-1
  kind: water
  gateway: GW-WATER-CTY
  slave: 5
  register: 68
  data_type: float64     # ← 水表：4 寄存器 double
  byte_order: big        # ABCD
  word_order: big
```

未写 `data_type` 时按 `uint32` 登记（现场 13 块电表的既有口径，行为不变）。

---

## 〇·补九、v1.7.4 变更（计量绑定树 + 按设备查询）★ 计量页查询必读

计量绑定改为 **左树右点位**：左侧 `车间 → 类型 → 设备` 可自由增删改，
右侧给选中设备勾选现有计量点。绑定树是**查询口径配置**，不复制、不修改原始读数。

### 1) 绑定树结构接口

| 接口 | 说明 |
| :--- | :--- |
| `GET /api/admin/meter-bindings/tree` | 返回完整绑定树 + 右侧计量点池 / 能源 / 建议词 |
| `POST /api/admin/meter-binding-workshops` | 新增车间 `{ name }` |
| `PUT/DELETE /api/admin/meter-binding-workshops/{id}` | 改名 / 删除车间（级联类型、设备、绑定关系） |
| `POST /api/admin/meter-binding-types` | 新增类型 `{ workshopId, energy, name }` |
| `PUT/DELETE /api/admin/meter-binding-types/{id}` | 改名 / 删除类型（能源不可改） |
| `POST /api/admin/meter-binding-devices` | 新增设备 `{ typeId, name }` |
| `PUT/DELETE /api/admin/meter-binding-devices/{id}` | 改名 / 删除设备 |
| `PUT /api/admin/meter-binding-devices/{id}/meters` | 保存右侧勾选 `{ meterCodes: string[] }` |

树响应示例：

```jsonc
{
  "workshops": [
    {
      "id": 1, "name": "碳水车间", "sort": 0, "typeCount": 2, "meterCount": 7,
      "types": [
        {
          "id": 1, "name": "生产用电", "usageType": "生产用电",
          "energy": "elec", "energyName": "电", "unit": "kWh", "sort": 0,
          "meterCount": 5,
          "devices": [
            {
              "id": 1, "name": "一线", "deviceName": "一线", "sort": 0,
              "typeId": 1, "typeName": "生产用电",
              "workshopId": 1, "workshopName": "碳水车间",
              "energy": "elec", "energyName": "电", "unit": "kWh",
              "meterCodes": ["E-A1-01", "E-A1-02"], "meterCount": 2,
              "meters": [
                { "id": 1, "code": "E-A1-01", "name": "一线生产线电表",
                  "workshopCode": "WS-CARB", "workshopName": "碳水车间",
                  "nodeCode": "W103", "nodeName": "一线", "nodeType": "line",
                  "usageType": "生产线用电", "deviceName": "生产线", "enabled": true }
              ]
            }
          ]
        }
      ]
    }
  ],
  "options": {
    "energies": [{ "code": "elec", "name": "电", "unit": "kWh" }],
    "workshops": [{ "code": "WS-CARB", "name": "碳水车间" }],
    "usageTypes": ["生产线用电", "辅机用电"],
    "deviceNames": ["生产线", "吹瓶机", "冰水", "高压"],
    "meters": [/* 全部计量点，字段同 devices[].meters */]
  }
}
```

规则：

- 车间 / 类型 / 设备都可以先建空节点，再给设备勾选计量点；
- 类型能源在创建后不可修改；重名车间、同车间同类型、同类型同设备返回 **409**；
- 设备勾选接口允许空数组（= 解绑全部），允许同一块表出现在多个设备中；
- 勾选的表必须与设备类型同能源，跨能源返回 **400**；
- 删除节点只删绑定关系，`energy_meter` / `energy_raw` / `energy_hourly` 不受影响。

### 2) `GET /api/energy/meter-categories` 的两种模式

| 模式 | 条件 | 返回 |
| :--- | :--- | :--- |
| **绑定树模式** | 该能源存在「绑定设备 + 至少一块启用表」 | 完全按绑定树输出；`workshopCode` 为 `BWS-<绑定车间ID>`，`bindingDriven=true` |
| **原始模式** | 该能源还没有任何可用绑定 | 按 `energy_meter.usage_type / device_name / 组织节点` 分组，`bindingDriven=false` |

绑定树模式的类型节点：

```jsonc
{
  "id": 1,
  "usageType": "生产用电",
  "energy": "elec",
  "bindingDriven": true,
  "deviceCount": 2,
  "bindings": [{
    "id": 1, "name": "一线", "deviceName": "一线",
    "meterCount": 2, "meterCodes": ["E-A1-01", "E-A1-02"],
    "meterNames": ["一线生产线电表", "一线吹瓶机电表"],
    "sort": 0, "bound": true
  }],
  "devices": [/* 该类型下所有设备引用到的物理表，去重；供「单块仪表」查询 */]
}
```

顶层仍返回 `count`（物理表去重数）与 `bindingCount`（绑定设备数）。
两种模式**同一能源互斥**：不会把固定分类和自定义分类混在一张下拉里。

### 3) `GET /api/energy/range` 新增/调整参数

| 参数 | 取值 | 说明 |
| :--- | :--- | :--- |
| `binding` | 绑定设备 ID | 按该设备右侧勾选的一组表求和 |
| `bindingType` | 绑定类型 ID | 合并该类型下所有设备的计量点（去重）后求和；用于第三级「全部设备」 |
| `meter` | 计量点编码 | 只看这一块表 |
| `workshop` | `BWS-<id>` 或真实车间编码 | 绑定查询传 `BWS-<id>`；原始模式仍传真实编码 |

优先级：`meter` > `binding` > `bindingType` > 原始三级维度。
`binding` / `bindingType` 与 `kind`、`workshop` 冲突时一律 **400**，不静默换口径。

响应会回显 `binding` / `bindingType` / `meter`，序列名按绑定树拼接：

```jsonc
{
  "binding": 1,
  "labels": ["11-10 06", "11-10 07", "..."],
  "series": [{
    "key": "focus",
    "name": "碳水车间 · 生产用电 · 一线",
    "unit": "kWh",
    "values": [null, 28.8, 85.9]
  }],
  "meterCount": 2,
  "totals": { "kwh": null }
}
```

⚠ `totals.kwh` 仍按严格口径：区间内有一个小时不成立即为 `null`，
不会因为「大部分小时有数」就给一个偏小的合计。

---

## 一、通用约定

### 1.1 基础信息

| 项 | 约定 |
| :--- | :--- |
| Base URL | `/api`（与前端同域，由 Nginx 反向代理到后端） |
| 协议 | 内网 HTTP（如需 HTTPS 见部署文档；注意 HTTPS 页面无法加载 HTTP 视频流） |
| 编码 | UTF-8 |
| 时间格式 | ISO 8601 带时区，如 `2026-09-22T09:58:48+08:00`；日期时间字符串为 `YYYY-MM-DD HH:mm:ss` |
| 数值格式 | JSON number（不用字符串）；金额/电量保留至接口约定的小数位 |

### 1.2 鉴权

```
Authorization: Bearer <token>
```

- **所有接口必须鉴权**，白名单接口需单独评审通过后方可放行（《项目规范》5.2）。
- 正式环境走**公司统一身份认证（SSO）**，不允许独立账号体系。
- Token 失效统一返回 `401`，前端会自动跳转登录页。

### 1.3 响应格式

**不使用 `{code, data, message}` 信封**，直接返回业务数据；错误用 HTTP 状态码 + body。

成功（200）：

```json
{ "now": "...", "workshop": { } }
```

失败：

```json
{ "detail": "接口返回结构不符合约定：缺少 workshop 字段" }
```

| 状态码 | 含义 | 前端行为 |
| :--- | :--- | :--- |
| 200 | 成功 | 正常渲染 |
| 400 | 参数错误 | 提示具体字段 |
| 401 | 未登录 / Token 失效 | 跳转登录页 |
| 403 | 无权限 | 提示无权限 |
| 404 | 资源不存在 | 提示不存在 |
| 500 | 服务端异常 | 提示稍后重试，**保留上一帧画面不闪屏** |

### 1.4 分页

请求参数：

| 参数 | 类型 | 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `page` | int | 1 | 页码，从 1 开始 |
| `pageSize` | int | 10 | 每页条数 |
| `keyword` | string | — | 关键词模糊检索 |

统一响应结构：

```json
{ "list": [], "total": 128, "page": 1, "pageSize": 10 }
```

### 1.5 ⚠ 最重要的一条：「未采集」不等于「0」

这是本系统最容易出错、且后果最严重的地方。

| 情况 | 正确返回 | 错误返回 | 说明 |
| :--- | :--- | :--- | :--- |
| 该时段还没到 | `output: null, future: true` | `output: 0` | 前端渲染虚线计划柱 |
| 该时段应报未报（电表失联） | `kwh: null` | `kwh: 0` | 前端标红「电表缺失」并计入完整率 |
| 确实是计划停机 | `output: 0, stopped: true` | `output: null` | 停机与缺数据是两件事，不能混 |

**补 0 会让大屏显示成「产量暴跌到 0」，属于造假曲线，比缺数据更糟。**

### 1.6 指标口径（后端计算，前端只展示）

| 指标 | 公式 | 注意 |
| :--- | :--- | :--- |
| 单位电耗 kWh/千瓶 | `小时电量 ÷ 小时产量 × 1000` | 产量为 0 时返回 `null`，不是 0 |
| 日达成率 % | `今日累计产量 ÷ 截至当前小时的应产 × 100` | 分母用 `planElapsed`，**不是全天计划** |
| 环比 % | `(本期 − 上期) ÷ 上期 × 100` | 上期为 0 或 null 时返回 `null` |
| 车间合计 | 各线求和 | 水/汽为车间总表，不做线别拆分 |

---

## 二、大屏接口

### 2.0 时间口径（v1.6.0 必读）

- **生产日 D = [D 06:00, D+1 06:00)**，标签用开始日期。全年的「日 / 月 / 年」都按生产日归集。
- `GET /api/energy/overview?date=YYYY-MM-DD`、`/api/energy/line/{code}?date=` 里的 `date`
  表示**生产日开始日**，不是自然日；不传时取当前生产日（06:00 前仍是前一天）。
- `/api/energy/range?date=YYYY-MM-DD` 等价于该生产日 06:00 → 次日 05:59；
  `from` / `to` 则是**绝对时钟时间**（小时精度）。`granularity=day` / `month` 的桶按生产日 /
  生产月归集，`granularity=hour` 仍是绝对时钟小时。
- 24 格分时的 `hour` 是**生产日序号 0—23**（0 = 06:00，18 = 次日 00:00）；实际时钟小时在
  `clock`，是否落在次日看 `dayOffset`（0/1）。前端必须用 `clock` 显示时间、用 `hour` 索引数组。
- 结算任务 `EEP-Rollup` 在 **06:30** 结算上一个生产日；覆盖率告警门槛 06:25。
- 产量接口的 `date` 同样表示生产日；`hour` 是生产日序号，另带 `clock` / `dayOffset`。

### 2.1 `GET /api/energy/overview`

一次返回大屏总览所需的**全部**数据（含 6 条产线、趋势、告警）。

**响应：** `EnergySnapshot`（完整定义见 `types.ts`）

```jsonc
{
  "now": "2026-09-22T09:58:48+08:00",
  "workshop": {
    "currentHour": 9,

    "lines": [
      {
        "id": "W103",
        "name": "一线",
        "rated": 30000,                    // 额定产能 瓶/小时
        "product": "冰红茶 500ml",
        "standardUnitKwh": 8.20,     // 未标定为 null，不要回退到硬编码
        "status": "running",               // running | slow | stopped
        "note": "",                        // 如「CIP 清洗停机」
        "dayOfYear": 265,

        "hours": [                         // ⚠ 长度固定 24，下标 = 生产日序号
          {
            "hour": 0,                 // 0 = 06:00（生产日序号）
            "clock": 6,                // 实际时钟小时
            "dayOffset": 0,            // 1 = 次日 00—05
            "output": 26141,               // 瓶；未到时段为 null
            "kwh": 197,                    // 刚过整点可能带 1 位小数
            "unitKwh": 7.54,               // 产量为 0 时为 null
            "stopped": false,
            "future": false,               // true = 未到时段
            "partial": false,              // true = 正在进行中的小时
            "projected": 26141,            // 仅 partial 时有值：整点预期产量
            "progress": 0.5                // 仅 partial 时有值：已过时间占比
          }
        ],

        "today":     { "output": 199200, "kwh": 1558, "unitKwh": 7.78,
                       "plan": 192100, "planFull": 480600, "rate": 103.7 },
        "yesterday": { "output": 194500, "kwh": 1520, "unitKwh": 7.82,
                       "fullOutput": 468000, "fullKwh": 3660 },

        "daily30":   [{ "label": "8/23", "output": 527580, "kwh": 4068, "unitKwh": 7.71 }],
        "heat":      [[2614, 2601, 2588]],  // 近 7 日 × 24 小时，单位「百瓶」，未上报为 null
        "heatDays":  ["9/16", "9/17", "9/18", "9/19", "9/20", "9/21", "9/22 今日"],

        "month": { "output": 18945100, "kwh": 147500 },
        "year":  { "output": 137930000, "kwh": 1078000,
                   "full": 190600000, "fullKwh": 1490000 }
      }
      // …W101 / W102 / W301 / W104 / W105 同构
    ],

    "today":     { "output": 835736, "kwh": 6863, "unitKwh": 8.21,
                   "plan": 810000, "waterT": 2340.1, "steamT": 175.5 },
    "yesterday": { "output": 777297, "kwh": 6455, "unitKwh": 8.30,
                   "waterT": 2176,   "steamT": 163.2 },

    "month": { "output": 47871200, "kwh": 385000 },
    "year":  { "output": 601830000, "kwh": 4809000 },

    "hours":     [{ "hour": 0, "clock": 6, "dayOffset": 0, "output": 76732, "kwh": 652,
                    "unitKwh": 8.50, "future": false, "partial": false }],
    "daily30":   [{ "label": "8/23", "output": 2183000, "kwh": 16900, "unitKwh": 7.74 }],
    "monthly12": [{ "label": "10月",  "output": 73180000, "kwh": 588000, "unitKwh": 8.03 }],
    "yearly5":   [{ "label": "2022年", "output": 818000000, "kwh": 6540000 }],

    "utility": {                          // 水 / 汽：只有车间总表
      "water": { "today": 2340.1, "yesterday": 2176, "rateNow": 286.4,
                 "unit": "t", "trend": [null, null, 268.2] },   // 24 个 t/h
      "steam": { "today": 175.5,  "yesterday": 163.2, "rateNow": 21.5,
                 "unit": "t", "trend": [null, null, 20.1] }
    },

    "targetUnitKwh": 8.20,             // 已标定产线的算术平均；未标定为 null
    "alerts": [
      { "level": "warn", "text": "四线本小时预计产量 16.6 千瓶，低于额定 75%", "time": "09:00:00" }
    ]
  }
}
```

**字段语义补充：**

| 字段 | 说明 |
| :--- | :--- |
| `currentHour` | 生产日序号 0—23（0 = 06:00）。车间级与产线级的 `hours[currentHour]` 即「进行中」的那一格 |
| `hours[i].partial` | `true` 时该小时未走完，`output`/`kwh` 为**已过时间的累计值**，`projected` 为整点预期值 |
| `hours[i].future` | `true` 时表示还没到，三个数值字段一律 `null` |
| `today.plan` | **截至当前小时**的应产（日达成率分母），不是全天计划 |
| `today.planFull` | 全天计划（供预测/展示） |
| `line.status` | `slow` 的判定用 `projected` 而非已缩放的 `output`，否则整点时刻会误判 |
| `heat` | 单位「百瓶」以压缩体积；`null` 表示该时段未上报 |
| `alerts[].level` | `err` 严重 / `warn` 警告 / `info` 提示；后端已按严重度排序 |

> **实现提醒（后端最容易踩的两个坑）**
> 1. 当前小时必须用**同一比例**同时缩放产量与电量。若产量按已过分钟缩放、电量按固定比例，
>    整点刚过时 `电量/产量` 会虚高到约 20 kWh/千瓶，导致全线误报。
> 2. 电量小于 20 kWh 时保留 1 位小数。整数取整会带来 ±0.5 kWh 误差，
>    除以小产量后放大成明显的单位电耗跳动。
>
> 参考实现（含全部口径修正）：`frontend/packages/shared/src/mock/energy.ts`

### 2.2 `GET /api/energy/line/{lineId}`

单条产线的聚合数据，用于单线详情页刷新（大屏当前从 overview 取，拆成独立接口可减流量）。

**路径参数：** `lineId` — 产线编号，如 `W103`

**响应：**

```jsonc
{ "now": "2026-09-22T09:58:48+08:00", "line": { /* 同 overview 中 lines[i] 的结构 */ } }
```

### 2.4 `GET /api/energy/range` ★ 按时间段查询用量（v1.2.2 新增）

大屏与后台**共用这一个接口**，保证两边数字同源。

| 参数 | 取值 | 说明 |
| :--- | :--- | :--- |
| `from` / `to` | `YYYY-MM-DD` | 日期区间，缺省为今天；最长 366 天 |
| `granularity` | `hour` / `day` / `month` | 默认 `day` |
| `scope` | `workshop` / `line` / `all` | 默认 `all`（车间合计 + 各线一次返回） |
| `line` | 如 `W103` | `scope=line` 时必填 |

```json
{
  "from": "2026-09-17", "to": "2026-09-23",
  "granularity": "day", "scope": "all",
  "labels": ["09-17", "09-18", "..."],
  "series": [
    { "key": "workshop", "name": "车间合计", "unit": "kWh", "values": [null, 434.9, null] },
    { "key": "W103", "name": "一线", "unit": "kWh", "values": [null, null, null] }
  ],
  "quality": ["missing", "ok", "missing"],
  "utility": { "water": [null], "steam": [0.69] },
  "totals": { "kwh": 434.9, "output": 0, "waterT": null, "steamT": 0.69 },
  "productionAvailable": false
}
```

**读法上要注意的：**

- `values` 里的 `null` = **该时段缺数**（并非 0）。某小时里只要有一块电表算不出可信差值，
  该小时合计就是 `null` —— 与小时接口同一条铁律，不返回偏小的值。
- `quality` 与 `labels` 一一对应：`ok` / `partial`（部分不可信）/ `missing`（缺数）。
  界面必须把 `missing` 段明确标出来，不能当 0 画。
- `productionAvailable = false` 时 `totals.output` 恒为 0：**产量侧尚未接入**，
  界面必须显示「产量未接入」，否则「区间产量 0」会被读成「这段时间没生产」。

数据来源按粒度分：
`hour` 读 `eep_hourly_usage`（小时差值真值表）；
`day` / `month` 读 `eep_period_summary`（与后台日汇总、大屏日月年 KPI 同源）。

### 2.3 `GET /api/energy/hourly`

原始小时明细，用于导出与对账。

**查询参数：**

| 参数 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `date` | string | 否 | `YYYY-MM-DD`，默认今天 |
| `lineId` | string | 否 | 不传则返回全部产线 |

**响应：** 明细数组

```jsonc
[
  { "lineId": "W103", "hour": 9, "output": 26141, "kwh": 197,
    "unitKwh": 7.54, "stopped": false, "reported": true }
]
```

---

## 三、认证接口

### 3.1 `POST /api/auth/login`

> ⚠ 正式环境应替换为 SSO 回调流程（`GET /api/auth/sso/callback`），
> 本节接口仅保留给前端框架联调与极端降级场景。

**请求：**

```json
{ "username": "admin", "password": "admin123", "remember": true }
```

**响应：**

```json
{
  "token": "eyJhbGciOi...",
  "user": {
    "username": "admin",
    "nickname": "超级管理员",
    "roleName": "超级管理员",
    "avatarText": "A"
  }
}
```

### 3.2 `POST /api/auth/logout`

**响应：** `204 No Content`（前端清本地 Token）

---

## 四、后台管理接口

> 所有列表接口均支持 §1.4 的分页参数与 `keyword` 检索，响应统一为 `PageResult<T>`。

### 4.1 首页看板

#### `GET /api/admin/overview`

**响应：** `AdminOverview`

```jsonc
{
  "kpi": {
    "todayOutput": 835736, "todayKwh": 6863, "unitKwh": 8.21,
    "activeAlarms": 3, "onlineGateways": 4, "totalGateways": 5,
    "dataQualityRate": 97.2
  },
  "hourly":      [{ "label": "09:00", "output": 76732, "kwh": 652, "unitKwh": 8.50 }],
  "daily30":     [{ "label": "8/23", "output": 2183000, "kwh": 16900, "unitKwh": 7.74 }],
  "monthly12":   [{ "label": "10月", "output": 73180000, "kwh": 588000, "unitKwh": 8.03 }],
  "lineUnitKwh": [{ "lineCode": "W103", "lineName": "一线", "unitKwh": 7.78, "standardUnitKwh": 8.20, "output": 199200 }],
  "targetUnitKwh": 8.20,
  "latestAlarms": [ /* AlarmRecord[]，见 4.4 */ ]
}
```

### 4.2 系统管理

| 方法 | 路径 | 响应元素类型 |
| :--- | :--- | :--- |
| GET | `/api/admin/users` | `SysUser` |
| GET | `/api/admin/roles` | `SysRole` |
| GET | `/api/admin/menus` | `SysMenu[]`（不分页，树形） |
| GET | `/api/admin/params` | `SysParam` |
| GET | `/api/admin/dicts` | `DictItem` |

**`SysUser` 字段：**

```jsonc
{
  "id": 1, "username": "zhangwei", "nickname": "张伟",
  "deptName": "灌装一车间", "roleName": "超级管理员",
  "phone": "13800138000", "email": "zhangwei@plant01.local",
  "status": "enabled",                       // enabled | disabled
  "lastLoginAt": "2026-09-22 08:31:00",
  "createdAt": "2026-01-11 09:20:11"
}
```

**`SysParam` 字段**（能耗阈值的唯一真值来源）：

```jsonc
{
  "id": 1, "key": "energy.target.unitKwh", "name": "单位电耗考核目标",
  "value": "8.20", "unit": "kWh/千瓶", "group": "能耗阈值",
  "remark": "车间合计口径，低于该值为达标"
}
```

### 4.3 生产与设备

| 方法 | 路径 | 响应元素类型 |
| :--- | :--- | :--- |
| GET | `/api/admin/lines` | `LineMaster` |
| GET | `/api/admin/meters` | `MeterPoint` |
| POST | `/api/admin/meters/{id}/test` | `MeterTestResult`（试采，**会更新**点位最近读数） |
| POST | `/api/admin/meters/{id}/current` | `MeterCurrentResult`（读取当前值，**只读不落库**，见 〇·补五） |
| GET | `/api/admin/gateways` | `Gateway[]`（不分页） |
| GET | `/api/admin/quality` | `DataQualityRow[]`（不分页） |

**`MeterPoint` 字段**（注意 `factor` 变比系数，填错会导致该点位用量整体偏移）：

```jsonc
{
  "id": 1, "code": "EM-A1-1001", "name": "一线 配电柜电表",
  "category": "电",                          // 电 | 水 | 汽 | 气
  "lineCode": "W103",
  "protocol": "Modbus TCP",                  // Modbus TCP | Modbus RTU | OPC UA | MQTT | DL/T645
  "address": "10.20.31.11:502",
  "unit": "kWh", "factor": 1,
  "status": "online",                        // online | offline | fault
  "lastAt": "2026-09-22 09:58:00"
}
```

**`DataQualityRow` 字段**（大屏数值可信度的体检表）：

```jsonc
{
  "lineCode": "W103", "lineName": "一线",
  "expectPoints": 24, "receivedPoints": 24, "missingPoints": 0,
  "rate": 100.0, "missingHours": "—",
  "lastAt": "2026-09-22 09:58:00"
}
```

### 4.4 告警（v1.5.4 已实现）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/admin/alarms` | 分页列表。支持 `status`（active/acked/resolved）与 `level`（critical/major/minor/info）筛选；**不传 status 返回全部**（历史页要看已恢复的） |
| POST | `/api/admin/alarms/{id}/ack` | 确认告警。请求体 `{ "by": "张三" }`，可省略（记为「未署名」） |

响应是统一分页壳：`{ "list": [AlarmRecord...], "total": 17, "page": 1, "pageSize": 10 }`。

**`AlarmRecord` 字段：**

```jsonc
{
  "id": 1,
  "code": "METER-UNCONNECTED:S-WS-01",       // 稳定标识：同一件事反复检测到只更新本条
  "level": "major",                          // critical | major | minor | info
  "category": "meter_unconnected",           // 见下表，决定「该找谁处理」
  "categoryLabel": "计量点未接入",
  "source": "碳水车间蒸汽表1#",
  "content": "计量点 S-WS-01 已登记但从未采到可信数据，未参与合计",
  "value": "0/1", "threshold": "24/24",      // 一律字符串（可能是「+12.4%」这类非数值）
  "status": "active",                        // active | acked | resolved
  "occurredAt": "2026-10-16 10:51:41",       // 首次
  "lastAt":    "2026-10-16 11:10:00",        // 最近一次仍在
  "repeat":    19,                           // 被评估命中的次数
  "resolvedAt": "",
  "ackedBy": "", "ackedAt": ""
}
```

**已实现的规则**（引擎：`apps/energy/services/alerts.py`）：

| category | 触发条件 | 级别 |
| :--- | :--- | :--- |
| `meter_unconnected` | 已登记启用，但**从未成功采到读数**（不参与合计，故必须显式报出） | major |
| `meter_collect_fail` | 最近一轮采集失败（`last_ok=false`），带出错误原因 | critical |
| `gateway_offline` | 该网关最近一轮点位**全部失败**（0/N）。⚠ 与网关列表页的「在线」徽标是两件事 | critical |
| `collect_stale` | 最新成功读数超过 `collect.stale_alert_hours` 未更新，或尚无任何数据 | critical |
| `hour_quality` | 近 24 小时出现 `reset`（换表/清零）或 `spike`（尖峰）。**不含 missing / partial** —— 缺数由覆盖率与采集失败覆盖，partial 由 `hour_deviation` 复核规则覆盖 | major |
| `hour_deviation` | 上一生产日出现 **partial** 小时（端点/区间偏差超过 `data_quality.deviation_minutes`），在 `data_quality.review_hour` 后生成；`value` 给差值、`threshold` 给实际时段；需人工确认，**不自动恢复**（v1.7.1） | minor |
| `coverage_low` | **上一生产日**（06:00—次日06:00）日汇总 `covered_count < expected_count`，即日合计少算了若干小时。**只判 06:30 结算后重算过的行**（`computed_at` ≥ 次日 06:25）：06:30 前的当天快照不是结论（含 06:00–06:30 重启触发的补跑）；仍挂着的历史告警所属日期也会一并复核，避免换日被误判为恢复（B-553 / v1.6.0） | minor |

⚠ **操作审计日志尚未实现**：契约原先要求「确认必须写审计日志」，而操作日志表还没建，
所以 `ack` 目前只写 `acked_by` / `acked_at` 两列。接口实现处有同样的注释，
不要以为已经在记审计。

**自愈与幂等约定**（前端与巡检都依赖它）：

- 同一 `code` 重复检测到只更新 `lastAt` / `repeat`，**不新增行**；
- 问题消失后下一轮评估自动转 `resolved`（只在本轮确实评估过该 category 时才判定）；
- 已 `acked` 的告警不会被下一轮改回 `active`，否则「确认」等于只静音一轮；
- 大屏 `/api/energy/overview` 的 `workshop.alerts` 读的是**同一张表**
  （级别映射 critical/major→err、minor→warn、info→info），
  另加一条按设计现算的「产量数据源未接入」说明 —— 它是数据源状态而非计量故障。

### 4.5 日志

| 方法 | 路径 | 响应元素类型 |
| :--- | :--- | :--- |
| GET | `/api/admin/logs/collect` | `CollectLog` |
| GET | `/api/admin/logs/operation` | `OperationLog` |
| GET | `/api/admin/logs/login` | `LoginLog` |

**`CollectLog`**（定时任务必须记录开始/结束时间、结果、影响行数）：

```jsonc
{
  "id": 1, "taskName": "整点数据采集 09:00",
  "gateway": "灌装一车间网关", "pointCount": 62, "rows": 124,
  "durationMs": 812,
  "result": "success",                       // success | partial | failed
  "message": "全部点位入库成功",
  "startedAt": "2026-09-22 09:00:02"
}
```

### 4.6 报表

| 方法 | 路径 | 响应元素类型 |
| :--- | :--- | :--- |
| GET | `/api/admin/reports` | `ReportTemplate[]` |

---

## 五、视频监控（go2rtc，不经后端）

视频链路**不经过 Django 后端**，浏览器直连 go2rtc 网关，避免后端成为视频流量瓶颈。

| 用途 | 地址 | 谁在用 |
| :--- | :--- | :--- |
| HLS | `{gateway}/api/stream.m3u8?src={name}` | **大屏首选**（hls.js + 自有 `<video>`，可校验出画） |
| MJPEG | `{gateway}/api/stream.mjpeg?src={name}` | **大屏兜底**（`<img>` 收到真实帧才算成功） |
| MSE 播放页 | `{gateway}/stream.html?src={name}&mode=mse` | 后台预览；大屏按 V 切到 mse 链路时启用（画面不可校验） |
| WebRTC 播放页 | `{gateway}/webrtc.html?src={name}` | 同上（画面不可校验） |
| 抓图 | `{gateway}/api/frame.jpeg?src={name}` | 后台缩略图 |
| 流列表 | `{gateway}/api/streams` | 后台「检测网关」自检 |

> **注意**：视频相关接口**不属于**后端契约范围，前端不通过 Django 取流。
> 大屏默认链路为 mse → hls → mjpeg（hls 用于兜底，因为跨域 iframe 内的播放状态不可观测
> （「只有声音没有画面」无法被前端发现），详见 `docs/02-开发记录及Bug总结.md` B-207。

> 网关地址与通道映射在 `frontend/packages/shared/src/config.ts` 的 `videoConfig` 中配置。
> 若希望通过后端转发（例如统一鉴权或网关不对外暴露），需要在后端增加
> `GET /api/admin/video/gateway`（返回网关地址与流名映射）并把前端 `videoConfig.go2rtc.base`
> 指向反向代理路径。**当前实现为浏览器直连，未占用后端接口。**

---

## 六、实现检查清单

后端实现完成后，请逐项确认：

- [ ] `GET /api/energy/overview` 返回的顶层含 `workshop` 字段（前端据此判定结构是否符合约定）
- [ ] `hours` 数组长度恒为 24，下标等于小时
- [ ] 未到时段的 `output`/`kwh`/`unitKwh` 均为 `null`（不是 0），且 `future: true`
- [ ] 当前小时用同一比例缩放产量与电量
- [ ] 电量小于 20 kWh 时保留 1 位小数
- [ ] 产线状态用 `projected` 判定
- [ ] `today.plan` 是「截至当前小时」的应产
- [ ] 所有列表接口返回 `{list, total, page, pageSize}`
- [ ] 错误响应为 `{detail: "..."}`，鉴权失败返回 401
- [ ] 所有接口已鉴权，白名单接口已评审
- [ ] 告警确认等敏感操作已写审计日志
- [ ] CORS 白名单已配置（未使用 `*`）
- [ ] OpenAPI 文档已同步（`docs/openapi.yaml`）
- [ ] 已用前端 `dataConfig.mode = 'api'` 实测通过，页面无报错、数值与能源系统对得上
