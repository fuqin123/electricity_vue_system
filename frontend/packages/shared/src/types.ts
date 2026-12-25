/**
 * 领域类型定义 —— 大屏与后台共用
 *
 * 数据口径说明（与采集侧约定）：
 *  - 电量 kWh      ：产线配电柜智能电表（Modbus TCP 网关），电表为累计值，入库前需差分得到小时电量
 *  - 产量 瓶       ：灌装机计数器 / 装箱机 PLC / MES 班次报工
 *  - 用水 t        ：车间进水总表（电磁流量计），仅车间级，无法拆分到线别
 *  - 用汽 t        ：蒸汽总表（涡街/孔板流量计，带温压补偿），仅车间级
 */

/**
 * 产线运行状态
 *
 * ⚠ `running` / `slow` / `stopped` 在**产量未接入**时的含义（v1.2.1 起）：
 *   产量数据源尚未改造，无法用产量判定产能利用率，
 *   因此这三个状态退化为**按用电负荷判定**：
 *     running —— 本小时有用电（≥ 该线基础负荷的 60%）
 *     slow    —— 本小时有用电但明显低于基础负荷（可能在停机/待机）
 *     stopped —— 本小时无任何用电
 *   前端会在产量未接入时同时标注「产量未接入」，避免把状态误读成产量结论。
 */
export type LineStatus = 'running' | 'slow' | 'stopped';

/** 告警级别 */
export type AlertLevel = 'err' | 'warn' | 'info';

/** 趋势维度：年 / 月 / 日 / 时 */
export type TrendDim = '年' | '月' | '日' | '时';

/* ══════════════════════════════════════════════════════════════
   大屏数据模型
   ══════════════════════════════════════════════════════════════ */

/** 单条产线的小时数据点 */
export interface HourPoint {
  /** 生产日序号 0—23（0 = 06:00，18 = 次日 00:00） */
  hour: number;
  /** 实际时钟小时 0—23（用于显示 06:00 … 05:00） */
  clock: number;
  /** 0 / 1：1 表示这一格落在生产日的次日（00—05） */
  dayOffset?: number;
  /** 产量（瓶）；未上报或未到时段为 null */
  output: number | null;
  /** 用电量（kWh）；未上报或未到时段为 null，刚过整点可能带 1 位小数 */
  kwh: number | null;
  /** 单位电耗（kWh/千瓶）；产量为 0 或未上报时为 null */
  unitKwh: number | null;
  /** 计划停机窗口（CIP / 换型 / 检修） */
  stopped?: boolean;
  /** 未到时段（预测态，前端渲染为虚线柱） */
  future?: boolean;
  /**
   * 本小时合计**不完整**。
   * ⚠ 它不等于「进行中」：进行中的小时（还没结束）和被排除过数据的已结束整点
   *   都会是 true。要判断「还在跑」只能比对 `currentHour`（见 B-518）。
   */
  partial?: boolean;
  /**
   * 采集侧数据质量。后端一直在发这个字段，此前类型没声明，
   * 于是前端只能拿 `partial` 猜状态，把已结束的异常整点显示成「进行中」（B-518）。
   * 文案见 `HOUR_QUALITY_LABEL`。
   */
  quality?: 'ok' | 'partial' | 'missing' | 'reset' | 'spike' | 'future';
  /** 整点预期产量，仅 partial 时有值，用于状态判定与展示；产量未接入时为 null */
  projected?: number | null;
  /** 已过时间占比 0—1，仅 partial 时有值 */
  progress?: number;
}

/** 趋势点（日 / 月 / 年）
 *  ⚠ `output` 允许为 null：产量数据源未接入（演示占位）时一律为 null，
 *    界面必须显示 `--`，不能把 null 当 0 —— 0 会被读成「确实没产出」。
 */
export interface TrendPoint {
  label: string;
  output: number | null;
  /**
   * 用电量。该周期没有任何可信小时差值时为 **null**（界面留空 / 显示 `--`），不是 0。
   * ⚠ 曾经声明为 `number`，于是 `x.kwh.toFixed()` 能通过类型检查并在运行时抛异常，
   *   把整张趋势图带走（B-513）；把 null 兜成 0 又会画出「用量暴跌」的假曲线（B-106）。
   */
  kwh: number | null;
  unitKwh?: number | null;
}

/** 单条产线的聚合统计 */
export interface LineData {
  id: string;
  name: string;
  /** 额定产能（瓶/小时） */
  rated: number;
  /** 额定产能换算成标箱/小时（v1.8.6）；没有标箱数据时退回 rated */
  ratedCases?: number;
  product: string;
  /** 标准电单耗（kWh/标箱，v1.14.0 口径修正：现场按标箱配置，界面原值显示）；未标定为 null，界面显示 -- */
  standardUnitKwh: number | null;
  status: LineStatus;
  /** 停机原因备注，如「CIP 清洗停机」 */
  note: string;
  hours: HourPoint[];
  today: {
    /** 产量未接入时为 null（显示 --），不是 0 */
    output: number | null;
    kwh: number;
    unitKwh: number | null;
    /** 截至当前小时的应产（日达成率分母） */
    plan: number;
    /** 全天计划 */
    planFull: number;
    rate: number;
    /**
     * 今日用电的采集覆盖度（已覆盖小时 / 应有小时）。
     * 进行中的周期不再因为「有 1 个小时缺数」就返回 null ——
     * 但必须把覆盖度显示出来，否则刚上线时「今日累计」会被读成「今天几乎没用电」。
     */
    kwhCoveredHours?: number;
    kwhExpectedHours?: number;
  };
  yesterday: {
    /** 产量未接入时为 null（显示 --），不是 0 */
    output: number | null;
    kwh: number;
    unitKwh: number | null;
    fullOutput: number | null;
    fullKwh: number;
  };
  /**
   * 近 30 日（**按日期正序**，末项 = 今日；X 轴从左向右读时间）
   * ⚠ 字段名里的 30 是桶数上限，语义是「日维度的趋势序列」，改名会牵动接口契约。
   */
  daily30: TrendPoint[];
  /** 近 12 个月（与总览同口径，供线别页的「月」维度切换；同样正序） */
  monthly12: TrendPoint[];
  /** 近 5 年（供线别页的「年」维度切换；同样正序，末项 = 今年） */
  yearly5: TrendPoint[];
  /** 近 7 日 × 24 小时产量，单位「百瓶」，未上报为 null */
  heat: (number | null)[][];
  heatDays: string[];
  month: { output: number | null; kwh: number };
  year: { output: number | null; kwh: number; full: number | null; fullKwh: number };
  dayOfYear: number;
}

/** 告警条目 */
export interface AlertItem {
  level: AlertLevel;
  text: string;
  time: string;
}

/** 水 / 汽 / 电量 单项用量
 *  ⚠ `today` / `yesterday` 允许为 null：取不到数就是未知，**不是 0**。
 *    后端在缺数时返回 null，前端必须显示 `--` 而不是 0。
 */
export interface UtilityMetric {
  today: number | null;
  yesterday: number | null;
  /** 当前瞬时流量 t/h */
  rateNow: number | null;
  unit: string;
  /** 24 小时趋势，未到时段为 null */
  trend: (number | null)[];
  /** 今日累计的采集覆盖度（已覆盖小时 / 应有小时） */
  coveredHours?: number;
  expectedHours?: number;
}

/** 车间级聚合数据 */
export interface WorkshopData {
  lines: LineData[];
  /** 实时车间电单耗（最近一个已结束小时的 车间电÷车间产量，v1.13.0） */
  realtimeUnitKwh?: number | null;
  today: {
    /** 产量未接入时为 null（显示 --），不是 0 */
    output: number | null;
    kwh: number;
    /** 产量未接入时为 null（算不出来），不要用 0 兜底 —— 0 会被读成「能效完美」 */
    unitKwh: number | null;
    plan: number;
    waterT: number | null;
    steamT: number | null;
    /** 今日用电的采集覆盖度，含义同 LineData.today */
    kwhCoveredHours?: number;
    kwhExpectedHours?: number;
  };
  yesterday: {
    /** 产量未接入时为 null（显示 --），不是 0 */
    output: number | null;
    kwh: number;
    unitKwh: number | null;
    waterT: number | null;
    steamT: number | null;
  };
  month: { output: number | null; kwh: number };
  year: { output: number | null; kwh: number };
  hours: HourPoint[];
  daily30: TrendPoint[];
  monthly12: TrendPoint[];
  yearly5: TrendPoint[];
  utility: { water: UtilityMetric; steam: UtilityMetric };
  /** 单位电耗考核目标 kWh/千瓶；未标定为 null，不要回退到硬编码值 */
  targetUnitKwh: number | null;
  alerts: AlertItem[];
  /** 排序与「第 N 点已出数」的锚点：查历史整日时为 23 */
  currentHour: number;
  /**
   * 真正「还没结束」的小时；查历史整日时为 null。
   * ⚠ 「进行中」只能比对这一个字段（B-522，与 B-518 同源）——
   *   拿 `currentHour` 当进行中，会让历史日的 23 点显示成「进行中」，
   *   而那一格其实早按聚合表结算完了。
   */
  ongoingHour?: number | null;
  /** 查看的是已经过完的一天 */
  dayClosed?: boolean;
}

/** 大屏顶层快照 —— 后端接口需返回同构对象 */
export interface EnergySnapshot {
  now: Date;
  workshop: WorkshopData;
  /**
   * 数据来源：
   *   'api'  —— 真实接口（现场采集数据）
   *   'mock' —— 演示数据。**只在后端不可达时降级产生**，
   *             此时 `notice` 一定有值，界面必须显示出来。
   *             绝不能把演示数据当真实数据展示（现场会据此做生产判断）。
   */
  source?: 'api' | 'mock';
  /** source = 'mock' 时的原因说明 */
  notice?: string;
}

/* ══════════════════════════════════════════════════════════════
   后台管理数据模型（本期为虚拟数据，字段与后续接口保持同构）
   ══════════════════════════════════════════════════════════════ */

/** 通用分页查询参数 */
export interface PageQuery {
  page: number;
  pageSize: number;
  keyword?: string;
  [key: string]: unknown;
}

/** 通用分页返回结构 */
export interface PageResult<T> {
  list: T[];
  total: number;
  page: number;
  pageSize: number;
}

/** 登录用户 */
export interface SysUser {
  id: number;
  username: string;
  nickname: string;
  /** 所属工厂/车间 */
  deptName: string;
  roleName: string;
  phone: string;
  email: string;
  status: 'enabled' | 'disabled';
  lastLoginAt: string;
  createdAt: string;
}

/** 角色 */
export interface SysRole {
  id: number;
  code: string;
  name: string;
  /** 绑定用户数 */
  userCount: number;
  remark: string;
  createdAt: string;
}

/** 菜单 / 权限项 */
export interface SysMenu {
  id: number;
  parentId: number;
  name: string;
  /** 路由路径或权限标识 */
  path: string;
  icon: string;
  type: 'catalog' | 'menu' | 'button';
  sort: number;
  visible: boolean;
}

/** 产线主数据（后台维护，大屏读取） */
export interface LineMaster {
  id: number;
  code: string;
  name: string;
  product: string;
  /** 额定产能 瓶/小时 */
  rated: number;
  workshop: string;
  /**
   * 组织节点类型（v1.5.2）：
   *   workshop 车间 / line 产线 / aux 辅助计量单元（辅机、瓶胚、调配）
   *
   * ⚠ 计量点的「所属产线」下拉必须按它分组：辅机与调配单元的电表挂在 aux 节点上，
   *   只列 `line` 会让现场根本选不到归属。
   */
  nodeType?: 'workshop' | 'line' | 'aux';
  /** 上级节点编码（产线/辅助单元指向所属车间；车间为空） */
  parentCode?: string | null;
  /** 上级节点名称 */
  parentName?: string | null;
  meterNo: string;
  counterNo: string;
  status: 'running' | 'idle' | 'maintenance';
  commissionedAt: string;
}

/**
 * 计量点位
 *
 * 字段分三段：
 *   ① 列表展示（category / address / protocol / status …）—— 后端按网关类型拼好，页面直接用；
 *   ② 可编辑配置（kind / slave / register / scale …）—— 后台表单回填与提交用；
 *   ③ 最近状态（lastValue / lastOk / todayUsage）—— 便于现场核对。
 * 与后端 `apps/energy/api.py` 的 `meter_json()` **一一对应**，改一边必须改另一边。
 */
/**
 * 寄存器数据类型（v1.5.3）。
 *
 * 它同时决定两件事，且是**唯一真值来源**：
 *   ① 拼出来是整数还是浮点数；
 *   ② 要读几个寄存器（16 位→1、32 位→2、64 位→4）。
 * 后端 `registers` 列是由它推导的兼容镜像，前端不要手填。
 */
export type MeterDataType =
  | 'uint16'
  | 'int16'
  | 'uint32'
  | 'int32'
  | 'float32'
  | 'float64';

/** 数据类型 → 寄存器个数（与后端 `EnergyMeter.REGISTERS_BY_TYPE` 一致，仅用于界面提示） */
export const REGISTERS_BY_DATA_TYPE: Record<MeterDataType, number> = {
  uint16: 1,
  int16: 1,
  uint32: 2,
  int32: 2,
  float32: 2,
  float64: 4
};

/** 数据类型下拉的可选项（界面与提示文案的唯一来源） */
export const METER_DATA_TYPE_OPTIONS: { value: MeterDataType; label: string }[] = [
  { value: 'uint16', label: '16 位无符号整数（1 个寄存器）' },
  { value: 'int16', label: '16 位有符号整数（1 个寄存器）' },
  { value: 'uint32', label: '32 位无符号整数（2 个寄存器）' },
  { value: 'int32', label: '32 位有符号整数（2 个寄存器）' },
  { value: 'float32', label: '32 位浮点数 IEEE754（2 个寄存器）' },
  { value: 'float64', label: '64 位双精度 IEEE754 / double（4 个寄存器）' }
];

export interface MeterPoint {
  /* ① 列表展示 */
  id: number;
  code: string;
  name: string;
  category: '电' | '水' | '汽' | '气';
  lineCode: string;
  protocol: string;
  address: string;
  unit: string;
  factor: number;
  status: 'online' | 'offline' | 'fault';
  lastAt: string;

  /* ② 可编辑配置 */
  kind: 'elec' | 'water' | 'steam';
  scope: 'line' | 'workshop';
  role: 'line' | 'aux' | 'total';
  gatewayId: number;
  gatewayCode: string;
  /** Modbus 从站号（串口服务器类型必填） */
  slave: number | null;
  /** 寄存器起始地址（串口服务器类型必填） */
  register: number | null;
  /**
   * 寄存器数量（v1.5.3 起是**推导值**，由 `dataType` 决定，后端保存时自动同步）。
   * 界面上只读展示，不要当作可编辑项 —— 手填会与读取长度冲突，
   * 而冲突的后果是「读少了寄存器」：不报错，只给出一个荒谬的读数。
   */
  registers: number;
  funcCode: number;
  /**
   * 寄存器数据类型（v1.5.3）。决定拼出整数还是浮点数，以及要读几个寄存器。
   *
   * ⚠ 现场并非所有表都是 32 位整数：碳水市政水表是 **IEEE754 双精度（float64）**，
   *   按 uint32 拼出来的是一个完全无关的大整数（不报错，只是数字荒谬）。
   */
  dataType: MeterDataType;
  /** 单个寄存器内部的字节序；与 `wordOrder` 共同决定 ABCD / CDAB / BADC / DCBA 四种排布 */
  byteOrder: 'big' | 'little';
  /** 字序（寄存器之间）：big 高字在前（ABCD）/ little 低字在前（CDAB） */
  wordOrder: 'big' | 'little';
  /** HTTP API 类型的接口路径 */
  urlPath: string;
  /** HTTP API 类型的请求参数（如 { cid: 135 }） */
  params: Record<string, unknown>;
  /** 累计值在响应里的取值路径，如 data.0.device_data.var1 */
  valuePath: string;
  /** 采集时间在响应里的取值路径 */
  timePath: string;
  /** 小时用量上限，超过判为异常尖峰 */
  maxHourly: number | null;
  enabled: boolean;
  /** 'config' 配置文件登记 / 'admin' 后台维护（后台改过的不会被 seed_registry 覆盖） */
  source: 'config' | 'admin';
  remark: string;
  assetNo: string;
  installDate: string;

  /* ③ 最近状态 */
  lastValue: number | null;
  lastOk: boolean;
  lastError: string;
  /** 今日已累计用量（只算可信小时） */
  todayUsage: number | null;
  todayHours: number;
}

/**
 * 采集网关
 *
 * 串口服务器（Modbus RTU over TCP）与第三方数据平台（HTTP API）共用一张表，
 * 靠 `kind` 区分；`host/port` 给串口服务器用，`baseUrl` 给 HTTP 平台用。
 */
export interface Gateway {
  id: number;
  code: string;
  name: string;
  kind: 'modbus_rtu_tcp' | 'http_api';
  protocol: string;
  ip: string;
  port: number | null;
  baseUrl: string;
  /** 一行地址摘要，日志与排障用 */
  endpoint: string;
  pointCount: number;
  status: 'online' | 'offline';
  lastHeartbeat: string;
  /**
   * 最近一次**失败证据**的时刻（v1.5.2，B-542）：连接测试失败、或整轮采集全失败。
   *
   * 在线判定是「最新证据优先」——若它比 `lastHeartbeat` 更新，网关即判离线。
   * 界面用它解释「明明有心跳，为什么显示离线」。
   */
  lastFailure?: string;
  timeoutMs: number;
  intervalSeconds: number;
  enabled: boolean;
  source: 'config' | 'admin';
  remark: string;
}

/** 告警记录 */
export interface AlarmRecord {
  id: number;
  code: string;
  level: 'critical' | 'major' | 'minor' | 'info';
  source: string;
  content: string;
  /** 触发值 / 阈值 */
  value: string;
  threshold: string;
  status: 'active' | 'acked' | 'resolved';
  occurredAt: string;
  ackedBy: string;
  ackedAt: string;
}

/** 数据采集日志 */
export interface CollectLog {
  id: number;
  taskName: string;
  gateway: string;
  pointCount: number;
  /** 影响行数 */
  rows: number;
  durationMs: number;
  result: 'success' | 'partial' | 'failed';
  message: string;
  startedAt: string;
}

/** 操作审计日志 */
export interface OperationLog {
  id: number;
  username: string;
  module: string;
  action: string;
  target: string;
  ip: string;
  ua: string;
  result: 'success' | 'failed';
  operatedAt: string;
}

/** 登录日志 */
export interface LoginLog {
  id: number;
  username: string;
  ip: string;
  location: string;
  browser: string;
  os: string;
  result: 'success' | 'failed';
  message: string;
  loginAt: string;
}

/** 标准单耗：配置页的一行 = 产线 × 瓶型容量，电/水/汽三列。 */
export interface StandardUnitRow {
  /** 稳定键：`line|bottleCapacity` */
  key: string;
  line: string;
  lineName: string;
  workshop: string;
  workshopCode: string;
  bottleCapacity: string;
  /** 键为 ELECTRIC / WATER / STEAM；null = 未标定，0 在界面显示 - */
  values: Record<string, number | null>;
  remark: string;
  updatedAt?: string | null;
  updatedBy?: string;
}

/**
 * 标准单耗配置项（v1.14.0 起口径可扩展）。
 * scope：workshop = 车间整体（电/水/汽）；ice_water / air / aux_all = 辅机分项
 * 预设（电）；`bw:<id>` / `bt:<id>` / `bd:<id>` = 计量绑定树的车间 / 类型 /
 * 设备（电，可添加，如给「调配用电」配标准）。瓶胚预设无行（只计电量），
 * 需要时对绑定类型「瓶胚用电」自行添加。
 */
export interface WorkshopStandardItem {
  scope: string;
  /** ELECTRIC / WATER / STEAM */
  energy: string;
  /** 口径显示名（绑定树对象实时解析，已删除节点如实标注） */
  label: string;
  name: string;
  /** 电 kWh/标箱，水 / 汽 kg/标箱 */
  unit: string;
  /** null = 未标定 */
  value: number | null;
}

/** 能源日报的辅机分项（v1.14.0）：瓶胚只计电量；单耗 = 用量 ÷ 全厂产量（kWh/标箱） */
export interface DailyReportAux {
  /** 瓶胚用电（kWh，不算单耗） */
  preformKwh: number | null;
  iceKwh: number | null;
  iceUnitKwh: number | null;
  /** 高低压（空压） */
  airKwh: number | null;
  airUnitKwh: number | null;
  /** 辅机整体 = 冰水 + 高低压（不含瓶胚 / 调配） */
  auxAllKwh: number | null;
  auxAllUnitKwh: number | null;
}

/** 能源日报的一行 = 一个生产日（06:00—次日 06:00）。 */
export interface DailyEnergyReportRow {
  day: string;
  /** 产线编码 → 该线当日用电(kWh)/产量(标箱)/电单耗(kWh/标箱) */
  lines: Record<string, { name: string; kwh: number | null; output: number | null; unitKwh: number | null }>;
  /** 线别用电小计（六线之和，含各线瓶胚 / 吹瓶机电表） */
  lineKwhSubtotal: number | null;
  /** 线别产量小计（标箱） */
  lineOutputSubtotal: number | null;
  /** 辅机分项（v1.14.0）：瓶胚只计电量；冰水 / 高低压 / 整体单耗 = 用量 ÷ 全厂产量 */
  aux: DailyReportAux;
  /** 辅机用电小计（辅机 / 瓶胚 / 调配等辅助计量单元节点之和，kWh） */
  auxKwh: number | null;
  /** 全厂总用电（= 线别小计 + 辅机小计） */
  totalKwh: number | null;
  /** 全厂用水量（t） */
  waterT: number | null;
  /** 成本水用量（t，外部接口每日一个数；缺失为 null） */
  costWaterT?: number | null;
  /** 水利用率 = 成本水 × 0.65 ÷ 总用水量 × 100%（%）；缺失为 null */
  waterUtilization?: number | null;
  /** 全厂用汽量（t） */
  steamT: number | null;
  /** 全厂产量（标箱） */
  totalOutput: number | null;
  /** 全厂电单耗（kWh/标箱） */
  totalUnitKwh: number | null;
  /** 水单耗（kg/标箱 = t×1000÷标箱） */
  waterUnitKg: number | null;
  /** 汽单耗（kg/标箱） */
  steamUnitKg: number | null;
  quality: string;
}

/** 能源报表查询结果（granularity：day 逐生产日 / month 逐月 / year 逐年） */
export interface DailyEnergyReport {
  from: string;
  to: string;
  granularity: 'day' | 'month' | 'year';
  lines: { code: string; name: string; /** 该线标准单耗（kWh/标箱，按当前产品容量）；null = 未标定 */ standard: number | null }[];
  /** 车间整体标准单耗（kWh/标箱，全厂概览节虚线用）；null = 未标定 */
  workshopStandard?: number | null;
  /** 车间水标准（kg/标箱，水单耗虚线用） */
  waterStandard?: number | null;
  /** 车间汽标准（kg/标箱，汽单耗虚线用） */
  steamStandard?: number | null;
  /** 辅机分项的标准单耗（kWh/标箱，配置页维护；null = 未标定显示 --） */
  auxStandards: { ice: number | null; air: number | null; auxAll: number | null };
  days: DailyEnergyReportRow[];
  note: string;
}

/** 新增/修改标准单耗时可选的组织节点 */
export interface StandardUnitLineOption {
  code: string;
  name: string;
  workshop: string;
  workshopCode: string;
  product: string;
  /** 从 product 提取的默认瓶型容量，如 500ml */
  capacity: string;
}

export interface StandardUnitOptions {
  workshops: { code: string; name: string }[];
  lines: StandardUnitLineOption[];
  energies: { code: string; name: string; unit: string; perUnit: string }[];
  rows: StandardUnitRow[];
}

/** 能源单价（能源配置管理 → 能源单价） */
export interface EnergyPriceRow {
  key: string;
  name: string;
  value: number | null;
  unit: string;
  group?: string;
  updatedAt?: string | null;
  updatedBy?: string;
}

/** 系统参数 */
export interface SysParam {
  id: number;
  key: string;
  name: string;
  /**
   * 参数值。**null = 未标定**，与「标定为 0」是两回事：
   * 例如「每月标准变动费用」为 null 时趋势图不画那条基准线，
   * 当成 0 会画出「实际费用远高于标准 0.00 元/箱」的假结论。
   */
  value: string | null;
  /** 后端给的可读值（未标定时为「未标定」），界面直接显示这个 */
  valueText?: string;
  unit: string;
  group: string;
  remark: string;
  updatedAt?: string;
  updatedBy?: string;
}

/** 字典项 */
export interface DictItem {
  id: number;
  dictType: string;
  label: string;
  value: string;
  sort: number;
  status: 'enabled' | 'disabled';
  remark: string;
}

/** 报表模板 */
export interface ReportTemplate {
  id: number;
  name: string;
  cycle: '日报' | '周报' | '月报' | '年报';
  scope: string;
  format: 'xlsx' | 'pdf' | 'csv';
  enabled: boolean;
  lastGeneratedAt: string;
}

/** 数据质量统计（按产线） */
export interface DataQualityRow {
  lineCode: string;
  lineName: string;
  expectPoints: number;
  receivedPoints: number;
  missingPoints: number;
  rate: number;
  missingHours: string;
  lastAt: string;
}

/** 后台首页看板指标 */
export interface AdminOverview {
  kpi: {
    /** 产量未接入时为 null（显示 --），不是 0 */
    todayOutput: number | null;
    todayKwh: number;
    /** 产量未接入时为 null（算不出来），不要用 0 兜底 */
    unitKwh: number | null;
    activeAlarms: number;
    onlineGateways: number;
    totalGateways: number;
    dataQualityRate: number;
  };
  /** 今日分时（车间合计） */
  hourly: TrendPoint[];
  /** 近 30 日 */
  daily30: TrendPoint[];
  /** 近 12 个月 */
  monthly12: TrendPoint[];
  /** 各线单位电耗对标 */
  lineUnitKwh: {
    lineCode: string;
    lineName: string;
    unitKwh: number | null;
    standardUnitKwh: number | null;
    output: number | null;
  }[];
  /** 车间目标（已标定产线的算术平均）；未标定为 null */
  targetUnitKwh: number | null;
  /** 最新告警 */
  latestAlarms: AlarmRecord[];
}

/* ══════════════════════════════════════════════════════════════
   产量 PLC 采集（v1.8.0）
   ══════════════════════════════════════════════════════════════ */

export type PlcMode = 'snap7' | 'simulated';
export type PlcArea = 'DB' | 'M' | 'I' | 'Q' | 'V';
export type PlcDataType = 'byte' | 'uint16' | 'int16' | 'uint32' | 'int32' | 'float32' | 'bool';
export type PlcCounterMode = 'cumulative' | 'instant';
export type PlcPointRole = 'case' | 'variety' | 'capacity' | 'in_count';

export interface PlcDevice {
  id: number;
  code: string;
  name: string;
  model: string;
  host: string;
  port: number;
  rack: number;
  slot: number;
  mode: PlcMode;
  timeoutMs: number;
  intervalSeconds: number;
  enabled: boolean;
  remark: string;
  endpoint: string;
  status: 'online' | 'offline';
  lastOkAt: string;
  lastFailAt: string;
  lastError: string;
  pointCount: number;
  updatedAt: string;
}

export interface PlcPoint {
  id: number;
  code: string;
  name: string;
  deviceId: number;
  deviceCode: string;
  area: PlcArea;
  areaLabel: string;
  dbNumber: number | null;
  startOffset: number;
  bitOffset: number | null;
  dataType: PlcDataType;
  dataTypeLabel: string;
  role: PlcPointRole;
  roleLabel: string;
  address: string;
  counterMode: PlcCounterMode;
  scale: number;
  unit: string;
  maxHourly: number | null;
  enabled: boolean;
  sort: number;
  description: string;
  simBase: number;
  simRate: number;
  lastValue: number | null;
  lastAt: string;
  lastOk: boolean | null;
  lastError: string;
}

export interface PlcTestItem {
  point: string;
  name: string;
  address: string;
  ok: boolean;
  value: number | null;
  error: string;
}

export interface PlcTestResult {
  ok: boolean;
  simulated: boolean;
  durationMs: number;
  items: PlcTestItem[];
}

/* ══════════════════════════════════════════════════════════════
   产量计量绑定（v1.8.0，与能源计量绑定独立）
   ══════════════════════════════════════════════════════════════ */

export interface ProductionBindingPoint {
  id: number;
  code: string;
  name: string;
  deviceId: number;
  deviceCode: string;
  deviceName: string;
  address: string;
  unit: string;
  counterMode: PlcCounterMode;
  role?: PlcPointRole;
  enabled: boolean;
}

/** 生产编码映射（v1.9.1）：品相 / 容量 / 入数 */
export interface VarietyCodeRow {
  id: number;
  code: number;
  name: string;
  /** 绑定线别 id 集合；空数组 = 全线通用（v1.13.1 多线别） */
  lineIds: number[];
  /** 绑定线别名（顿号连接）；空 = 全线通用 */
  lineName: string;
  sort: number;
  enabled: boolean;
}

export interface CapacityCodeRow {
  id: number;
  code: number;
  capacityMl: number;
  /** 标箱换算分母；为空表示该容量暂不计算标箱 */
  standardInCount: number | null;
  lineIds: number[];
  lineName: string;
  sort: number;
  enabled: boolean;
}

export interface InCountCodeRow {
  id: number;
  code: number;
  inCount: number;
  lineIds: number[];
  lineName: string;
  sort: number;
  enabled: boolean;
}

export interface ProductCodesResult {
  varieties: VarietyCodeRow[];
  capacities: CapacityCodeRow[];
  inCounts: InCountCodeRow[];
}

export interface ProductionBindingDeviceNode {
  id: number;
  name: string;
  sort: number;
  typeId: number;
  typeName: string;
  workshopId: number;
  workshopName: string;
  lineCode: string | null;
  lineName: string;
  countsOutput: boolean;
  pointCodes: string[];
  pointCount: number;
  points: ProductionBindingPoint[];
}

export interface ProductionBindingTypeNode {
  id: number;
  name: string;
  sort: number;
  devices: ProductionBindingDeviceNode[];
  pointCount: number;
}

export interface ProductionBindingWorkshopNode {
  id: number;
  name: string;
  sort: number;
  types: ProductionBindingTypeNode[];
  typeCount: number;
  pointCount: number;
}

export interface ProductionBindingOptions {
  workshops: { code: string; name: string }[];
  lines: { code: string; name: string; product: string; rated: number }[];
  points: ProductionBindingPoint[];
}

export interface ProductionBindingTreeResult {
  workshops: ProductionBindingWorkshopNode[];
  options: ProductionBindingOptions;
}

export interface ProductionBindingDevicePayload {
  typeId: number;
  name: string;
  lineCode?: string | null;
  countsOutput?: boolean;
  sort?: number;
}

/** PLC 设备历史读数（v1.8.3） */
export interface PlcReadingRow {
  id: number;
  collectTime: string;
  device: string;
  deviceName: string;
  deviceId: number;
  point: string;
  pointName: string;
  pointId: number;
  role: PlcPointRole;
  roleLabel: string;
  address: string;
  unit: string;
  value: number | null;
  ok: boolean;
  error: string;
  hourDelta: number | null;
  hourStatus: 'ok' | 'insufficient' | 'reset' | 'code' | 'spec';
  hourNote: string;
}

export interface PlcReadingQuery {
  from: string;
  to: string;
  device?: number | string;
  point?: number | string;
  ok?: 0 | 1;
  page?: number;
  pageSize?: number;
}

export interface PlcReadingPage {
  list: PlcReadingRow[];
  total: number;
  page: number;
  pageSize: number;
}
