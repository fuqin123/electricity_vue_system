/**
 * charts —— 所有 ECharts 配置工厂
 * 统一深色主题与轴样式，与原设计稿保持一致。
 */
import * as echarts from 'echarts';
import {
  hexA,
  HOUR_QUALITY_LABEL,
  int as fmtInt,
  lineColors,
  pad2,
  palette as P,
  thresholds,
  type HourPoint,
  type LineData,
  type TrendDim,
  type TrendPoint,
  type UtilityMetric,
  type WorkshopData
} from '@eep/shared';

const FONT_CN = 'PingFang SC, Microsoft YaHei, sans-serif';
const FONT_NUM = 'JetBrains Mono, monospace';

/* ── 公共样式 ───────────────────────────────────────────── */
function tip() {
  return {
    trigger: 'axis' as const,
    backgroundColor: 'rgba(8,10,38,.94)',
    borderColor: 'rgba(124,140,255,.45)',
    borderWidth: 1,
    padding: [8, 12],
    textStyle: { color: P.t2, fontSize: 11, fontFamily: FONT_CN },
    axisPointer: { type: 'line' as const, lineStyle: { color: 'rgba(124,140,255,.5)', width: 1 } }
  };
}

function catAxis(data: (string | number)[], opts: { gap?: boolean; interval?: number | 'auto'; rotate?: number } = {}) {
  return {
    type: 'category' as const,
    data,
    boundaryGap: opts.gap !== false,
    axisLine: { lineStyle: { color: 'rgba(255,255,255,.12)' } },
    axisTick: { show: false },
    axisLabel: {
      color: P.t5,
      fontSize: 10,
      fontFamily: FONT_NUM,
      interval: opts.interval === undefined ? ('auto' as const) : opts.interval,
      rotate: opts.rotate ?? 0,
      margin: 10
    },
    splitLine: { show: false }
  };
}

function valAxis(
  name = '',
  // v1.14.0：max 支持函数式（ECharts 原生能力）—— 标准虚线的轴 max 要按
  // 「数据 max 与标准 × 1.15 取大」动态抬升，固定 number 表达不了。
  opts: {
    min?: number;
    max?: number | ((v: { max: number }) => number);
    fmt?: (v: number) => string;
    position?: 'left' | 'right';
  } = {}
) {
  return {
    type: 'value' as const,
    name,
    nameTextStyle: { color: P.t5, fontSize: 10, padding: [0, 0, 0, -4] },
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: {
      color: P.t5,
      fontSize: 10,
      fontFamily: FONT_NUM,
      formatter: opts.fmt ?? ((v: number) => String(v))
    },
    splitLine: { lineStyle: { color: P.grid, type: [3, 6] as number[] } },
    min: opts.min,
    max: opts.max,
    position: opts.position
  };
}

function gridBox(o: { left?: number; right?: number; top?: number; bottom?: number } = {}) {
  return {
    left: o.left ?? 8,
    right: o.right ?? 12,
    top: o.top ?? 22,
    bottom: o.bottom ?? 4,
    containLabel: true
  };
}

const grad = (
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  stops: [number, string][]
): echarts.graphic.LinearGradient =>
  new echarts.graphic.LinearGradient(x1, y1, x2, y2, stops.map(([offset, color]) => ({ offset, color })));

/**
 * 缩放 + 保留小数位，**缺数（null）原样传成 null**。
 *
 * ⚠ 两种写法都会出错，而且错得很安静（B-513）：
 *   · `(v / div).toFixed(n)` —— v 为 null 时 JS 把 null 当 0 参加运算，
 *     得到 0，图上就是一根「这个周期没用电」的零高度柱，正是铁律禁止的补 0；
 *   · `v.toFixed(n)` —— v 为 null 时抛 TypeError，
 *     整个 computed 崩掉，**一整张趋势图直接不渲染**。
 * 传 null 给 ECharts 才是正确表达：柱子留空、折线断开。
 *
 * 非零值被舍成 0 时自动加精度（同 B-101 的教训）：
 * 单线一年只用 23 kWh，在「万kWh」轴上按 2 位小数会显示成 0，
 * 读起来就是「这一年没用电」—— 量级正常、没有报错的假数字最危险。
 */
function scale(v: number | null | undefined, div: number, digits: number): number | null {
  if (v === null || v === undefined || Number.isNaN(v)) return null;
  if (v === 0) return 0;
  for (let d = digits; d <= digits + 6; d++) {
    const s = +(v / div).toFixed(d);
    if (s !== 0) return s;
  }
  return +(v / div).toFixed(digits + 6);
}

/**
 * 趋势图各维度的取数与显示单位。
 *
 * ⚠ 除数与单位文案必须同源：之前图例在模板里写死「万瓶 / 万kWh」，
 *   而「年」维度实际按亿出数、「时」维度按千出数 —— 图例和 tooltip 互相打脸（B-514）。
 *   模板一律读本表，不要再各写一套。
 */
export interface TrendUnits {
  outDiv: number;
  outUnit: string;
  kwhDiv: number;
  kwhUnit: string;
  digits: number;
}

/** 车间总览（量级大） */
export const OVERVIEW_TREND: Record<TrendDim, TrendUnits> = {
  年: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e8, kwhUnit: '亿kWh', digits: 3 },
  月: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e4, kwhUnit: '万kWh', digits: 3 },
  日: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e4, kwhUnit: '万kWh', digits: 3 },
  时: { outDiv: 1, outUnit: '箱', kwhDiv: 1, kwhUnit: 'kWh', digits: 3 }
};

/** 单线（量级比车间小得多，电量用 kWh / 万kWh） */
export const LINE_TREND: Record<TrendDim, TrendUnits> = {
  年: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e4, kwhUnit: '万kWh', digits: 3 },
  月: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e4, kwhUnit: '万kWh', digits: 3 },
  日: { outDiv: 1e4, outUnit: '万标箱', kwhDiv: 1e4, kwhUnit: '万kWh', digits: 3 },
  时: { outDiv: 1, outUnit: '箱', kwhDiv: 1, kwhUnit: 'kWh', digits: 3 }
};

/** 取某维度的数据源；「时」= 当日逐小时，其余 = 周期总计。序列一律时间正序，末项是本期。 */
type TrendRow = { label?: string; output: number | null; kwh: number | null; unitKwh?: number | null };
function pickRows(
  scope: { hours: HourPoint[]; daily30: TrendPoint[]; monthly12: TrendPoint[]; yearly5: TrendPoint[] },
  dim: TrendDim
): TrendRow[] {
  if (dim === '时') return scope.hours;
  if (dim === '日') return scope.daily30;
  if (dim === '月') return scope.monthly12;
  return scope.yearly5;
}
function pickLabels(scope: { hours: HourPoint[] }, dim: TrendDim, rows: TrendRow[]): string[] {
  if (dim === '时') return scope.hours.map((x) => `${pad2(x.clock)}:00`);
  return rows.map((x) => x.label ?? '');
}

/* ══════════════════════════════════════════════════════════
   大屏一 · 产量与用电趋势（年 / 月 / 日 / 时）
   ══════════════════════════════════════════════════════════ */
export function overviewTrendOption(ws: WorkshopData, dim: TrendDim): echarts.EChartsOption {
  const t = OVERVIEW_TREND[dim];
  const rows = pickRows(ws, dim);
  const labels = pickLabels(ws, dim, rows);
  const out = rows.map((x) => scale(x.output, t.outDiv, t.digits));
  const kwh = rows.map((x) => scale(x.kwh, t.kwhDiv, t.digits));
  const uq = t.outUnit;
  const eq = t.kwhUnit;

  return {
    animationDuration: 600,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{ axisValue: string; marker: string; seriesName: string; value: number | null }>;
        let s = `<b style="color:#c9d0f5;font-weight:500">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          const u = p.seriesName.includes('产量') ? uq : eq;
          s += `${p.marker}${p.seriesName}：<b style="font-family:monospace">${p.value ?? '--'}</b> ${u}<br>`;
        });
        return s;
      }
    },
    legend: { show: false },
    grid: gridBox({ top: 26, left: 4, right: 6, bottom: 2 }),
    xAxis: catAxis(labels, { interval: labels.length > 24 ? 2 : 0 }),
    yAxis: [valAxis('', { min: 0 }), { ...valAxis('', { min: 0 }), splitLine: { show: false } }],
    series: [
      {
        name: '产量',
        type: 'bar',
        data: out,
        yAxisIndex: 0,
        barMaxWidth: 26,
        barGap: '10%',
        itemStyle: {
          borderRadius: [3, 3, 0, 0],
          color: grad(0, 1, 0, 0, [
            [0, hexA(P.primary, 0.45)],
            [1, P.cyan]
          ])
        }
      },
      {
        name: '用电量',
        type: 'line',
        data: kwh,
        yAxisIndex: 1,
        smooth: true,
        symbol: 'circle',
        symbolSize: 5,
        lineStyle: { width: 2, color: P.magenta, shadowColor: hexA(P.magenta, 0.55), shadowBlur: 8 },
        itemStyle: { color: P.magenta, borderColor: '#0a0d3a', borderWidth: 1.5 },
        connectNulls: false,
        areaStyle: {
          color: grad(0, 0, 0, 1, [
            [0, hexA(P.magenta, 0.22)],
            [1, hexA(P.magenta, 0)]
          ])
        }
      }
    ]
  };
}

/* ══════════════════════════════════════════════════════════
   大屏一 · 六条产线产量与单位电耗对比
   ══════════════════════════════════════════════════════════ */
/**
 * 大屏一 · 六条产线横向对比
 *
 * ⚠ 与单线趋势图同一套自适应口径（ADR-013）：
 *   · 产量已接入 → 条长＝本生产日产量（万标箱），右侧标单位电耗；
 *   · 产量未接入 → 条长＝本生产日用电量（kWh），右侧标「用电量 · 占车间合计比例」。
 * 原来只画产量：产量为 null 时柱子长度 0，**右侧标签也随柱子一起不渲染**，
 * 于是 958px 宽的面板只有最左边 40px 有线名，看起来像「图没对齐边界 / 图坏了」（B-515）。
 * 缺数时给「--」而不是把整条抹掉。
 */
export function overviewLinesCompareOption(ws: WorkshopData): echarts.EChartsOption {
  const byOutput = ws.lines.some((l) => l.today.output !== null);
  /** 条长用的原始值 */
  const raw = (l: LineData): number | null => (byOutput ? l.today.output : l.today.kwh);
  const ls = [...ws.lines].sort((a, b) => (raw(a) ?? 0) - (raw(b) ?? 0));
  const cats = ls.map((l) => l.name || l.id);
  /** 车间合计（只累加有可信值的线），用于「占车间」 */
  const kwhTotal = ws.lines.reduce((a, l) => a + (l.today.kwh ?? 0), 0);
  const data = ls.map((l) => {
    const v = raw(l);
    return {
      value: byOutput ? scale(v, 10000, 3) : scale(v, 1, 0),
      unitKwh: l.today.unitKwh,
      rate: l.today.rate,
      plan: scale(l.today.plan, 10000, 3),
      kwh: scale(l.today.kwh, 1, 0),
      share: kwhTotal > 0 && l.today.kwh !== null ? +((l.today.kwh / kwhTotal) * 100).toFixed(3) : null,
      color: lineColors[l.id]
    };
  });
  type Row = (typeof data)[number];

  return {
    animationDuration: 600,
    tooltip: {
      ...tip(),
      trigger: 'item',
      formatter: (p: unknown) => {
        const d = (p as { data: Row }).data;
        const n = (v: number | null, u = '') => `${v ?? '--'}${u}`;
        return (
          `<b style="color:#fff">${(p as { name: string }).name}</b><br>` +
          (byOutput
            ? `本生产日产量：<b style="font-family:monospace">${n(d.value, ' 万标箱')}</b><br>` +
              `计划产量：<b style="font-family:monospace">${n(d.plan, ' 万标箱')}</b><br>` +
              `达成率：<b style="font-family:monospace">${d.rate}%</b><br>`
            : `本生产日用电：<b style="font-family:monospace">${n(d.kwh, ' kWh')}</b><br>` +
              `占车间合计：<b style="font-family:monospace">${n(d.share, '%')}</b><br>` +
              `本生产日产量：<b style="font-family:monospace">--</b>（产量未接入）<br>`) +
          `单位电耗：<b style="font-family:monospace">${d.unitKwh === null ? '--' : (d.unitKwh / 1000).toFixed(3)}</b> kWh/箱`
        );
      }
    },
    // 右侧要留够：最长标签「52.75 万瓶  ·  7.71 kWh/千瓶」约 155px，
    // 原来只留 132px，标签会被画布右边缘裁掉（同 B-515 的「没对齐边界」）
    grid: gridBox({ left: 4, right: 170, top: 12, bottom: 2 }),
    xAxis: valAxis('', { min: 0 }),
    yAxis: {
      ...catAxis(cats, { gap: true }),
      axisLabel: { color: P.t2, fontSize: 11, fontFamily: FONT_CN }
    },
    series: [
      {
        type: 'bar',
        data,
        barMaxWidth: 14,
        itemStyle: {
          borderRadius: [0, 7, 7, 0],
          color: (p: unknown) => {
            const c = (p as { data: Row }).data.color;
            return grad(0, 0, 1, 0, [
              [0, hexA(c, 0.3)],
              [1, c]
            ]);
          }
        },
        label: {
          show: true,
          position: 'right',
          distance: 8,
          formatter: (p: unknown) => {
            const d = (p as { data: Row }).data;
            const u = d.unitKwh === null ? '--' : (d.unitKwh / 1000).toFixed(3);
            const over = d.unitKwh !== null && d.unitKwh > thresholds.unitKwhHigh;
            if (byOutput) {
              return `{a|${d.value ?? '--'} 万标箱}{b|  ·  }{${over ? 'e' : 'c'}|${u}}{d| kWh/箱}`;
            }
            return `{a|${d.kwh ?? '--'} kWh}{b|  ·  }{c|${d.share ?? '--'}}{d| % 车间}`;
          },
          rich: {
            a: { color: '#e8ecff', fontSize: 12, fontFamily: FONT_NUM },
            b: { color: '#5f6ba8', fontSize: 11 },
            c: { color: P.cyan, fontSize: 11, fontFamily: FONT_NUM },
            d: { color: '#5f6ba8', fontSize: 10 },
            e: { color: P.amber, fontSize: 11, fontFamily: FONT_NUM }
          }
        }
      }
    ]
  };
}

/* ══════════════════════════════════════════════════════════
   本生产日分时单耗（实际折线 + 标准虚线）
   ══════════════════════════════════════════════════════════ */
/**
 * v1.14.0：现场要求把右上角从「分时产量与电耗」换成「实际单耗 + 标准单耗」。
 *   · 实际 = 逐小时单位电耗（接口 unitKwh 为 kWh/千标箱，÷1000 换成 kWh/箱）；
 *   · 标准 = 橙色虚线（markLine，与后台计量页同款表达）：总览传车间标准
 *     （targetUnitKwh）、单线传该线标准（standardUnitKwh），单位均为 kWh/标箱
 *     原值，**不要**再 ÷1000（v1.14.0 口径修正，现场按标箱配置）；
 *   · 产量缺失 / 为 0 / 未来时段的小时单耗为 null —— 留空断线，绝不补 0；
 *   · 带标准线时轴 max 抬到盖过标准值（留 15% 余量）—— 否则实际值远低于
 *     标准时 markLine 画在网格外，看起来就是「没有虚线」（v1.13.3 同款坑）。
 */
export function unitByHourChartOption(
  hours: HourPoint[],
  currentHour: number,
  standard: number | null
): echarts.EChartsOption {
  const cats = hours.map((x) => pad2(x.clock));
  const unit = hours.map((x) => {
    if (x.future || x.unitKwh === null || x.unitKwh === undefined) return null;
    return +(x.unitKwh / 1000).toFixed(3);
  });
  const hasStd = standard !== null && standard > 0;
  const stdText = hasStd ? (standard as number).toFixed(3) : '';

  return {
    animationDuration: 600,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{ dataIndex: number; marker: string; seriesName: string; value: number | null }>;
        if (!arr.length) return '';
        const idx = arr[0].dataIndex;
        const h = hours[idx];
        /**
         * 状态后缀与「本线小时明细」同一套判定：进行中只看是不是当前整点，
         * 已结束的异常小时必须写异常，不能因为 `partial` 就写进行中（B-518）。
         */
        const state = h.future
          ? '计划'
          : h.hour === currentHour
            ? '进行中'
            : h.quality && h.quality !== 'ok'
              ? (HOUR_QUALITY_LABEL[h.quality] ?? '异常')
              : '';
        let head =
          `<b style="color:#c9d0f5">${cats[idx]} 时</b>` +
          (state ? `<span style="color:#5f6ba8"> · ${state}</span>` : '') +
          '<br>';
        arr.forEach((p) => {
          if (p.value === null || p.value === undefined) return;
          head += `${p.marker}${p.seriesName}：<b style="font-family:monospace">${p.value}</b> kWh/箱<br>`;
        });
        if (!hasStd) {
          head += `<span style="color:#5f6ba8">标准单耗未标定</span>`;
        }
        return head;
      }
    },
    grid: gridBox({ top: 26, left: 2, right: 4, bottom: 2 }),
    xAxis: catAxis(cats, { interval: 1 }),
    yAxis: [
      valAxis('kWh/箱', {
        min: 0,
        // v1.14.0：轴标签统一 3 位小数 —— max 抬升函数算出的分割值会带出
        // 0.16674999999999998 这类浮点尾巴（现场反馈 2026-12-23）
        fmt: (v: number) => v.toFixed(3),
        ...(hasStd ? { max: (v: { max: number }) => Math.max(v.max, (standard as number) * 1.15) } : {})
      })
    ],
    series: [
      {
        name: '实际单耗',
        type: 'line',
        data: unit,
        smooth: true,
        symbol: 'circle',
        symbolSize: 4,
        showSymbol: false,
        lineStyle: { width: 2, color: P.cyan, shadowColor: hexA(P.cyan, 0.5), shadowBlur: 6 },
        itemStyle: { color: P.cyan },
        connectNulls: false,
        areaStyle: {
          color: grad(0, 0, 0, 1, [
            [0, hexA(P.cyan, 0.22)],
            [1, hexA(P.cyan, 0)]
          ])
        },
        ...(hasStd
          ? {
              markLine: {
                silent: true,
                symbol: 'none',
                lineStyle: { type: 'dashed' as const, width: 1.6, color: P.amber },
                label: {
                  formatter: `标准 ${stdText}`,
                  position: 'insideEndTop' as const,
                  color: P.amber,
                  fontSize: 10,
                  fontFamily: FONT_CN
                },
                data: [{ yAxis: standard }]
              }
            }
          : {})
      }
    ]
  };
}

/* ══════════════════════════════════════════════════════════
   水/汽 车间总表白
   ══════════════════════════════════════════════════════════ */
export function utilitySparkOption(util: { water: UtilityMetric; steam: UtilityMetric }): echarts.EChartsOption {
  // v1.13.0：X 轴按**生产日序**排列（第一格 = 06:00，最后一格 = 次日 05:00），
  // 与趋势数据（trend[i] = 生产日第 i 格）对齐；旧口径 00—23 时钟序会把
  // 06:00 起的生产日序列画错位，且起始不在 6 点。
  const cats: string[] = [];
  for (let i = 0; i < 24; i++) cats.push(pad2((6 + i) % 24));

  return {
    animationDuration: 500,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{ axisValue: string; marker: string; seriesName: string; value: number | null }>;
        let s = `<b style="color:#c9d0f5">${arr[0].axisValue} 时</b><br>`;
        arr.forEach((p) => {
          if (p.value === null || p.value === undefined) return;
          s += `${p.marker}${p.seriesName}：<b style="font-family:monospace">${p.value}</b> t/h<br>`;
        });
        return s;
      }
    },
    grid: { left: 4, right: 4, top: 8, bottom: 2, containLabel: true },
    xAxis: catAxis(cats, { interval: 5, gap: false }),
    // v1.13.0：水（左轴）/ 汽（右轴）双纵轴 —— 水的量级远大于汽，共用单轴时
    // 汽线贴底根本读不出数
    yAxis: [
      valAxis('水 t/h', { min: 0 }),
      valAxis('汽 t/h', { min: 0, position: 'right' })
    ],
    series: [
      {
        name: '水',
        type: 'line',
        data: util.water.trend,
        smooth: true,
        symbol: 'none',
        lineStyle: { width: 1.8, color: P.cyan },
        areaStyle: {
          color: grad(0, 0, 0, 1, [
            [0, hexA(P.cyan, 0.28)],
            [1, hexA(P.cyan, 0)]
          ])
        }
      },
      {
        name: '汽',
        type: 'line',
        yAxisIndex: 1,
        data: util.steam.trend,
        smooth: true,
        symbol: 'none',
        lineStyle: { width: 1.8, color: P.magenta },
        areaStyle: {
          color: grad(0, 0, 0, 1, [
            [0, hexA(P.magenta, 0.22)],
            [1, hexA(P.magenta, 0)]
          ])
        }
      }
    ]
  };
}

/* ══════════════════════════════════════════════════════════
   大屏二 · 单线趋势（年 / 月 / 日 / 时，与总览同口径可切换）
   ══════════════════════════════════════════════════════════ */

/**
 * 单线产量与用能趋势（可切换年 / 月 / 日 / 时）
 *
 * v1.8.5：中心图恢复「产量 + 用电量」双轴；单位电耗不再占用第二条曲线，
 * 实际 / 标准单耗改在面板右上角单独显示。这样产量与能源始终都在图里，
 * 不会因为单耗算得出来就把用电量整条替换掉。
 */
export function lineTrendOption(line: LineData, dim: TrendDim): echarts.EChartsOption {
  const t = LINE_TREND[dim];
  const rows = pickRows(line, dim);
  const labels = pickLabels(line, dim, rows);
  const out = rows.map((x) => scale(x.output, t.outDiv, t.digits));
  const kwh = rows.map((x) => scale(x.kwh, t.kwhDiv, t.digits));
  /** 产量与用电量的显示单位：单线量级比车间小得多，每个维度用各自的合适单位 */
  const outUnit = t.outUnit;
  const kwhUnit = t.kwhUnit;

  return {
    animationDuration: 600,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{ axisValue: string; marker: string; seriesName: string; value: number | null }>;
        let s = `<b style="color:#c9d0f5">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          if (p.value === null || p.value === undefined) return;
          const u = p.seriesName.includes('产量') ? outUnit : kwhUnit;
          s += `${p.marker}${p.seriesName}：<b style="font-family:monospace">${p.value}</b> ${u}<br>`;
        });
        return s;
      }
    },
    grid: gridBox({ top: 28, left: 4, right: 6, bottom: 2 }),
    xAxis: catAxis(labels, { interval: labels.length > 24 ? 2 : 4 }),
    yAxis: [
      valAxis('', { min: 0 }),
      { ...valAxis('', { min: 0 }), splitLine: { show: false } }
    ],
    series: [
      {
        name: '产量',
        type: 'bar',
        data: out,
        yAxisIndex: 0,
        barMaxWidth: 26,
        itemStyle: {
          borderRadius: [3, 3, 0, 0],
          color: grad(0, 1, 0, 0, [
            [0, hexA(P.primary, 0.45)],
            [1, P.cyan]
          ])
        }
      },
      {
        name: '用电量',
        type: 'line',
        data: kwh,
        yAxisIndex: 1,
        connectNulls: false,
        smooth: 0.35,
        symbol: 'circle',
        symbolSize: 5,
        lineStyle: { width: 1.8, color: P.amber },
        itemStyle: { color: P.amber, borderColor: '#0a0d3a', borderWidth: 1.5 },
        areaStyle: {
          color: grad(0, 0, 0, 1, [
            [0, hexA(P.amber, 0.22)],
            [1, hexA(P.amber, 0)]
          ])
        }
      }
    ]
  };
}

/* ══════════════════════════════════════════════════════════
   大屏二 · 近 7 日 × 24 小时产量热力图
   ══════════════════════════════════════════════════════════ */
export function lineHeatmapOption(line: LineData): echarts.EChartsOption {
  const hours: string[] = [];
  for (let i = 0; i < 24; i++) hours.push(pad2((6 + i) % 24));
  const daysAsc = [...line.heatDays].reverse(); // ECharts y 轴自下而上
  const data: [number, number, number][] = [];
  let max = 0;
  line.heat.forEach((row, dayIdx) => {
    const y = line.heat.length - 1 - dayIdx;
    row.forEach((v, h) => {
      if (v === null) return;
      data.push([h, y, v]);
      if (v > max) max = v;
    });
  });

  return {
    animationDuration: 500,
    tooltip: {
      ...tip(),
      trigger: 'item',
      formatter: (p: unknown) => {
        const v = (p as { value: [number, number, number] }).value;
        return (
          `<b style="color:#c9d0f5">${daysAsc[v[1]]}  ${hours[v[0]]}:00</b><br>` +
          `产量：<b style="font-family:monospace">${fmtInt(v[2] * 100)}</b> 箱`
        );
      }
    },
    grid: { left: 4, right: 4, top: 8, bottom: 26, containLabel: true },
    xAxis: {
      ...catAxis(hours, { gap: true }),
      splitArea: { show: false },
      axisLabel: { color: P.t5, fontSize: 9, interval: 2, fontFamily: FONT_NUM }
    },
    yAxis: {
      ...catAxis(daysAsc, { gap: true }),
      splitArea: { show: false },
      axisLabel: { color: P.t3, fontSize: 10, fontFamily: FONT_NUM }
    },
    visualMap: {
      min: 0,
      max: Math.max(max, 1),
      calculable: false,
      orient: 'horizontal',
      left: 'center',
      bottom: 0,
      itemWidth: 10,
      itemHeight: 90,
      textStyle: { color: P.t5, fontSize: 9, fontFamily: FONT_NUM },
      text: ['高', '低'],
      inRange: { color: ['#141a49', '#2a3690', '#5865f2', '#00b0f4', '#7fe3ff'] }
    },
    series: [
      {
        type: 'heatmap',
        data,
        itemStyle: { borderColor: 'rgba(4,6,31,.85)', borderWidth: 1.5, borderRadius: 2 },
        emphasis: { itemStyle: { borderColor: '#fff', borderWidth: 1.5 } },
        progressive: 0
      }
    ]
  };
}
