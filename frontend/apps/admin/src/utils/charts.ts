/**
 * 后台图表配置工厂（亮色主题）
 * 配色取自源力设计系统 chart-1..5：蓝 / 绿 / 黄 / 红 / 深灰
 */
import type { EChartsOption } from "echarts";
import type { CostWaterRow, TrendPoint } from "@eep/shared";

const C = {
  blue: "#1664ff",
  green: "#2a814b",
  amber: "#bd7e00",
  red: "#d7312a",
  slate: "#4e5969",
  axis: "#86909c",
  grid: "#eaedf1",
  text: "#1d2129",
  /** 单耗专用色（v1.8.6）：紫罗兰，与蓝/绿/黄/红四种用量色都能区分 */
  unit: "#722ed1",
  /** 标准单耗参考线（v1.13.4）：橙色虚线，与紫罗兰单耗曲线、蓝/绿用量产量都区分开 */
  standard: "#fa8c16",
};

/** 单耗曲线统一颜色 —— 后台所有单耗曲线共用（数据中心累计单耗、计量页单耗） */
export const UNIT_COLOR = C.unit;
/** 标准单耗虚线颜色（v1.13.4，计量页单耗图的参考线） */
export const STANDARD_COLOR = C.standard;

const FONT = "PingFang SC, Microsoft YaHei, sans-serif";

function tip() {
  return {
    trigger: "axis" as const,
    backgroundColor: "#ffffff",
    borderColor: "#dde2e9",
    borderWidth: 1,
    padding: [8, 12],
    textStyle: { color: C.text, fontSize: 12, fontFamily: FONT },
    extraCssText:
      "box-shadow: 0 5px 15px rgba(12,13,14,.08);border-radius:4px;",
    axisPointer: {
      type: "line" as const,
      lineStyle: { color: "#d1d5da", width: 1 },
    },
  };
}

function catAxis(labels: string[], interval: number | "auto" = "auto") {
  return {
    type: "category" as const,
    data: labels,
    boundaryGap: true,
    axisLine: { lineStyle: { color: C.grid } },
    axisTick: { show: false },
    axisLabel: {
      color: C.axis,
      fontSize: 11,
      fontFamily: FONT,
      interval,
      margin: 10,
    },
    splitLine: { show: false },
  };
}

function valAxis(name = "") {
  return {
    type: "value" as const,
    name,
    nameTextStyle: { color: C.axis, fontSize: 11, fontFamily: FONT },
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: C.axis, fontSize: 11, fontFamily: FONT },
    splitLine: { lineStyle: { color: C.grid, type: [3, 4] as number[] } },
  };
}

/**
 * 缩放 + 保留小数位，缺数（null）原样传成 null。
 * 与大屏同一条规矩：null 参加除法会被当成 0，图上就成了「这个周期没用电」（B-513）；
 * 非零值被舍成 0 时自动加精度，避免「23 kWh 在万kWh 轴上显示成 0」。
 */
function scale(
  v: number | null | undefined,
  div: number,
  digits: number,
): number | null {
  if (v === null || v === undefined || Number.isNaN(v)) return null;
  if (v === 0) return 0;
  for (let d = digits; d <= digits + 6; d++) {
    const s = +(v / div).toFixed(d);
    if (s !== 0) return s;
  }
  return +(v / div).toFixed(digits + 6);
}

/** 产量柱 + 用电折线（双轴） */
export function outputKwhOption(
  points: TrendPoint[],
  opts: {
    labelInterval?: number | "auto";
    outDiv?: number;
    kwhDiv?: number;
    outUnit?: string;
    kwhUnit?: string;
  } = {},
): EChartsOption {
  const outDiv = opts.outDiv ?? 10000;
  const kwhDiv = opts.kwhDiv ?? 10000;
  const outUnit = opts.outUnit ?? "万瓶";
  const kwhUnit = opts.kwhUnit ?? "万kWh";

  return {
    animationDuration: 520,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          axisValue: string;
          marker: string;
          seriesName: string;
          value: number;
        }>;
        let s = `<b style="color:${C.text}">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          const u = p.seriesName.includes("产量") ? outUnit : kwhUnit;
          s += `${p.marker}${p.seriesName}：<b>${p.value ?? "--"}</b> ${u}<br>`;
        });
        return s;
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    grid: { left: 4, right: 4, top: 34, bottom: 2, containLabel: true },
    xAxis: catAxis(
      points.map((p) => p.label),
      opts.labelInterval ?? "auto",
    ),
    yAxis: [valAxis(""), { ...valAxis(""), splitLine: { show: false } }],
    series: [
      {
        name: "产量",
        type: "bar",
        // 产量未接入（null）时保留 null：柱子留空，tooltip 显示 --，不能当 0 画
        data: points.map((p) => scale(p.output, outDiv, 2)),
        barMaxWidth: 22,
        itemStyle: {
          borderRadius: [2, 2, 0, 0],
          color: {
            type: "linear",
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color: C.blue },
              { offset: 1, color: "rgba(22,100,255,.35)" },
            ],
          },
        },
      },
      {
        name: "用电量",
        type: "line",
        yAxisIndex: 1,
        data: points.map((p) => scale(p.kwh, kwhDiv, 3)),
        // 缺数周期之间不连线（拿两端凑中间那段没采集的时段）
        connectNulls: false,
        smooth: true,
        symbol: "circle",
        symbolSize: 5,
        lineStyle: { width: 2, color: C.amber },
        itemStyle: { color: C.amber, borderColor: "#fff", borderWidth: 1.5 },
      },
    ],
  };
}

/** 单位电耗横向对标（各产线） */
/**
 * 各线单位电耗对标
 *
 * ⚠ `unitKwh` 允许为 null（产量未接入时算不出来）。
 *   这类产线**不参与排序**，只在图末以「--」列出 —— 不能按 0 排序，
 *   否则算不出来的线会排在最前面，看起来像「能效最好的线」。
 */
export function unitKwhCompareOption(
  rows: { lineCode: string; lineName: string; unitKwh: number | null; standardUnitKwh?: number | null }[],
  target: number | null,
): EChartsOption {
  // v1.14.0 口径统一：实际值（接口 unitKwh，kWh/千标箱）÷1000 换成 kWh/标箱，
  // 与标准值（现场按 kWh/标箱 配置）同量级才能比较 —— 此前直接拿 147.6 和
  // 0.145 比，六条线全被判成「超标（红）」，tooltip 也显示成 147.600 kWh/标箱。
  const prepared = rows.map((r) => ({
    ...r,
    actual: r.unitKwh === null ? null : r.unitKwh / 1000,
  }));
  const sorted = [...prepared].sort((a, b) => {
    if (a.actual === null) return 1;
    if (b.actual === null) return -1;
    return a.actual - b.actual;
  });

  return {
    animationDuration: 520,
    tooltip: {
      ...tip(),
      trigger: "item",
      formatter: (p: unknown) => {
        const d = p as { name: string; value: number | null; data?: { standard?: number | null } };
        if (d.value === null || d.value === undefined) {
          return `<b style="color:${C.text}">${d.name}</b><br>单位电耗：<b>--</b>（产量未接入，算不出来）`;
        }
        const std = d.data?.standard ?? target;
        if (std === null || std === undefined) {
          return (
            `<b style="color:${C.text}">${d.name}</b><br>` +
            `单位电耗：<b>${d.value.toFixed(3)}</b> kWh/标箱<br>` +
            `标准单耗未标定（后台「能源配置管理 → 标准单耗配置」维护）`
          );
        }
        const diff = ((d.value - std) / std) * 100;
        return (
          `<b style="color:${C.text}">${d.name}</b><br>` +
          `单位电耗：<b>${d.value.toFixed(3)}</b> kWh/标箱<br>` +
          `标准 ${std.toFixed(3)} · 偏离 <b style="color:${diff > 0 ? C.red : C.green}">${diff > 0 ? "+" : ""}${diff.toFixed(3)}%</b>`
        );
      },
    },
    grid: { left: 4, right: 72, top: 8, bottom: 2, containLabel: true },
    xAxis: {
      ...valAxis(""),
      max: (v: { max: number }) => Math.ceil(v.max * 1.15),
    },
    yAxis: {
      ...catAxis(
        sorted.map((r) => r.lineName.replace(" 生产线", "")),
        0,
      ),
      axisLabel: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    series: [
      {
        type: "bar",
        barMaxWidth: 16,
        data: sorted.map((r) => {
          const std = r.standardUnitKwh ?? target;
          return r.actual === null
            ? {
                // 产量未接入：给 null（柱不画），标签单独显示「--」
                value: null,
                name: r.lineName,
                standard: std,
                label: { show: true, formatter: "--", color: C.slate },
              }
            : {
                value: +r.actual.toFixed(3),
                name: r.lineName,
                standard: std,
                itemStyle: {
                  borderRadius: [0, 2, 2, 0],
                  color: std !== null && std !== undefined && r.actual > std ? C.red : C.green,
                },
              };
        }),
        label: {
          show: true,
          position: "right",
          distance: 8,
          color: C.slate,
          fontSize: 12,
          fontFamily: FONT,
          formatter: "{c}",
        },
        markLine: target === null
          ? undefined
          : {
              silent: true,
              symbol: "none",
              lineStyle: { color: C.blue, type: [4, 4], width: 1.4 },
              data: [{ xAxis: target }],
              label: {
                formatter: `车间目标 ${target}`,
                color: C.blue,
                fontSize: 11,
                position: "end",
              },
            },
      },
    ],
  };
}

/** 单指标柱状图（用于水耗 / 汽耗等） */
export function simpleBarOption(
  labels: string[],
  values: number[],
  opts: {
    name: string;
    unit?: string;
    color?: string;
    labelInterval?: number | "auto";
  } = { name: "数值" },
): EChartsOption {
  const unit = opts.unit ?? "";
  const color = opts.color ?? C.blue;

  return {
    animationDuration: 520,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          axisValue: string;
          marker: string;
          seriesName: string;
          value: number;
        }>;
        return `<b style="color:${C.text}">${arr[0].axisValue}</b><br>${arr[0].marker}${arr[0].seriesName}：<b>${arr[0].value}</b> ${unit}`;
      },
    },
    grid: { left: 4, right: 4, top: 22, bottom: 2, containLabel: true },
    xAxis: catAxis(labels, opts.labelInterval ?? "auto"),
    yAxis: valAxis(""),
    series: [
      {
        name: opts.name,
        type: "bar",
        barMaxWidth: 22,
        data: values,
        itemStyle: {
          borderRadius: [2, 2, 0, 0],
          color: {
            type: "linear",
            x: 0,
            y: 0,
            x2: 0,
            y2: 1,
            colorStops: [
              { offset: 0, color },
              { offset: 1, color: `rgba(${hexToRgb(color)},.35)` },
            ],
          },
        },
      },
    ],
  };
}

function hexToRgb(hex: string): string {
  const h = hex.replace("#", "");
  return `${parseInt(h.slice(0, 2), 16)},${parseInt(h.slice(2, 4), 16)},${parseInt(h.slice(4, 6), 16)}`;
}

export const chartColors = C;

/* ══════════════════════════════════════════════════════════════
   v1.4.0 数据中心：按能源的累计趋势图 + 单箱变动费用主图
   ══════════════════════════════════════════════════════════════ */

/**
 * 三条序列的单位天然不同（kWh / 瓶 / kWh每千瓶），**绝不能塞进同一根轴**：
 * 共轴会让小的那条被压成贴地直线，读图的人就以为「这条线没用过多少」。
 * 所以用三根轴：左＝累计用量，右＝累计产量，再往右偏移一根＝累计单耗。
 * 某条整段为空（产量未接入时的常态）就把那根轴**整条隐藏**，
 * 而不是留一根 0—1 的空轴让人以为图坏了。
 */
export interface EnergyCumulativeInput {
  labels: string[];
  usage: (number | null)[];
  usageUnit: string;
  output: (number | null)[];
  unitUse: (number | null)[];
  /** 单耗轴标题，如 'kWh/箱' 或 'kg/箱' */
  unitUseLabel: string;
  /** 产量单位（v1.8.4：标箱优先，历史数据退回瓶） */
  outputUnit?: string;
  color: string;
  labelInterval?: number | "auto";
}

const hasValue = (arr: (number | null)[]) =>
  arr.some((v) => v !== null && v !== undefined);

export function energyCumulativeOption(
  i: EnergyCumulativeInput,
): EChartsOption {
  const showOutput = hasValue(i.output);
  const showUnit = hasValue(i.unitUse);
  // 单耗轴在产量未接入时全空 → 只画累计用量一条，图例也要跟着少一项
  const series: Record<string, unknown>[] = [
    {
      name: `累计用量（${i.usageUnit}）`,
      type: "line",
      yAxisIndex: 0,
      data: i.usage,
      connectNulls: false,
      smooth: true,
      symbol: "circle",
      symbolSize: 5,
      lineStyle: { width: 2.2, color: i.color },
      itemStyle: { color: i.color, borderColor: "#ffffff", borderWidth: 1.5 },
      areaStyle: { color: i.color, opacity: 0.12 },
    },
  ];
  if (showOutput) {
    series.push({
      name: `累计产量（${i.outputUnit ?? "标箱"}）`,
      type: "bar",
      yAxisIndex: 1,
      data: i.output,
      barMaxWidth: 18,
      // 与能源计量页的产量柱同色（#2a814b），避免同一个「产量」在两个页面是两个颜色
      itemStyle: { color: "#2a814b", opacity: 0.75, borderRadius: [2, 2, 0, 0] },
    });
  }
  if (showUnit) {
    // v1.8.6：单耗曲线统一用紫罗兰，与「累计用量」蓝线、产量绿柱明确区分
    const unitColor = UNIT_COLOR;
    series.push({
      name: `累计单耗（${i.unitUseLabel}）`,
      type: "line",
      yAxisIndex: 2,
      data: i.unitUse,
      connectNulls: false,
      smooth: true,
      symbol: "circle",
      symbolSize: 5,
      lineStyle: { width: 1.8, color: unitColor, type: [6, 4] },
      itemStyle: { color: unitColor, borderColor: "#ffffff", borderWidth: 1.5 },
    });
  }

  const yAxis: Record<string, unknown>[] = [
    { ...valAxis(i.usageUnit), position: "left" },
    {
      ...valAxis(""),
      position: "right",
      show: showOutput,
      splitLine: { show: false },
    },
    {
      ...valAxis(i.unitUseLabel),
      position: "right",
      offset: showOutput ? 56 : 0,
      show: showUnit,
      splitLine: { show: false },
    },
  ];

  return {
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          marker: string;
          seriesName: string;
          value: number | null;
          axisValue: string;
        }>;
        let s = `<b style="color:${C.text}">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          s += `${p.marker}${p.seriesName}：<b>${p.value ?? "--"}</b><br>`;
        });
        return s;
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    grid: {
      left: 4,
      // v1.8.6：containLabel 已把右轴标签宽度算进绘图区，这里的 right 只是
      // 标签外侧的空白。旧值 116 会在最右一列数字后再空出约 100px（现场反馈
      // 「右侧空白太大」），收到 24px 即可，仍能容纳偏移 56px 的单耗轴标签。
      right: 24,
      top: 56,
      bottom: 2,
      containLabel: true,
    },
    xAxis: catAxis(i.labels, i.labelInterval ?? "auto"),
    yAxis,
    series,
  } as EChartsOption;
}

/**
 * 水单耗主图（v1.8.8）：工厂水用量柱（t）+ 产量柱（标箱）+ 单耗线（kg/箱）。
 *
 * 水单耗已扣成本水；成本水缺失的日期单耗为 null，线在这里断开，不补 0。
 * 产量未接入时整根产量轴隐藏，图例同步少一项。
 * v1.14.0：补上车间水标准单耗（kg/标箱）虚线 —— 单耗轴上的橙色虚线
 * （与电计量页同款）；未标定（null）不画。带标准线时必须把轴 max 抬到
 * 盖过标准值（留 15% 余量），否则 markLine 画在网格外，看起来就是
 * 「没有虚线」（v1.13.3 生产实测的同一类坑）。
 */
export function unitConsumptionOption(
  labels: string[],
  usageT: (number | null)[],
  unitKg: (number | null)[],
  outputCases: (number | null)[] = [],
  outputUnit = "标箱",
  color = "#387bff",
  standard: number | null = null
): EChartsOption {
  const xs = labels.map((l) => (l.length > 7 ? l.slice(5) : l));
  const showOutput = hasValue(outputCases);
  const hasStandard = standard !== null && standard > 0;
  // 所有计算得到的数值统一保留 3 位小数（v1.8.8）
  const fmt = (v: number | null | undefined) =>
    v === null || v === undefined ? "--" : Number(v).toFixed(3);

  const series: Record<string, unknown>[] = [
    {
      name: "工厂水用量（t）",
      type: "bar",
      yAxisIndex: 0,
      data: usageT,
      barMaxWidth: 18,
      itemStyle: { color, opacity: 0.7, borderRadius: [2, 2, 0, 0] },
    },
  ];
  if (showOutput) {
    series.push({
      name: `产量（${outputUnit}）`,
      type: "bar",
      yAxisIndex: 1,
      data: outputCases,
      barMaxWidth: 18,
      // 与能源计量页的产量柱同色，避免同一个「产量」在不同页面是不同颜色
      itemStyle: { color: "#2a814b", opacity: 0.75, borderRadius: [2, 2, 0, 0] },
    });
  }
  series.push({
    name: "单耗（kg/箱）",
    type: "line",
    yAxisIndex: showOutput ? 2 : 1,
    data: unitKg,
    connectNulls: false,
    smooth: true,
    symbol: "circle",
    symbolSize: 5,
    lineStyle: { width: 2, color: UNIT_COLOR },
    itemStyle: { color: UNIT_COLOR, borderColor: "#ffffff", borderWidth: 1.5 },
    ...(hasStandard
      ? {
          markLine: {
            silent: true,
            symbol: "none",
            lineStyle: { type: "dashed" as const, width: 1.6, color: STANDARD_COLOR },
            label: {
              formatter: `标准 ${Number(standard).toFixed(3)}`,
              position: "insideEndTop" as const,
              color: STANDARD_COLOR,
              fontSize: 11,
              fontFamily: FONT,
            },
            data: [{ yAxis: Number(standard) }],
          },
        }
      : {}),
  });

  const yAxis: Record<string, unknown>[] = [
    { ...valAxis("t"), position: "left", min: 0 },
  ];
  if (showOutput) {
    yAxis.push({
      ...valAxis(outputUnit),
      position: "right",
      min: 0,
      splitLine: { show: false },
    });
  }
  yAxis.push({
    ...valAxis("kg/箱"),
    position: "right",
    offset: showOutput ? 56 : 0,
    min: 0,
    splitLine: { show: false },
    ...(hasStandard
      ? { max: (v: { max: number }) => Math.max(v.max, Number(standard) * 1.15) }
      : {}),
  });

  return {
    animationDuration: 520,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          axisValue: string;
          marker: string;
          seriesName: string;
          value: number | null;
        }>;
        if (!arr.length) return "";
        let s = `<b style="color:${C.text}">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          if (p.value === null || p.value === undefined) return;
          const u = p.seriesName.includes("单耗")
            ? " kg/箱"
            : p.seriesName.includes("产量")
              ? ` ${outputUnit}`
              : " t";
          s += `${p.marker}${p.seriesName}：<b>${fmt(p.value)}</b>${u}<br>`;
        });
        return s;
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    grid: { left: 4, right: 24, top: 56, bottom: 2, containLabel: true },
    xAxis: catAxis(xs, xs.length > 24 ? 2 : "auto"),
    yAxis,
    series,
  } as EChartsOption;
}

/**
 * 成本水日用量与水利用率（v1.8.8）。
 *
 * 两根柱：总用水量（本系统水表生产日 06:00—次日 06:00 合计）/ 成本水用量（外部接口）；
 * 一条线：水利用率（%）。只有日粒度，缺数留空，不补 0。
 */
export function costWaterOption(rows: CostWaterRow[]): EChartsOption {
  const labels = rows.map((r) => r.date.slice(5));
  const total = rows.map((r) => r.totalWaterT);
  const cost = rows.map((r) => r.costWaterT);
  const util = rows.map((r) => r.utilization);
  return {
    animationDuration: 520,
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          axisValue: string;
          marker: string;
          seriesName: string;
          value: number | null;
        }>;
        if (!arr.length) return "";
        let s = `<b style="color:${C.text}">${arr[0].axisValue}</b><br>`;
        arr.forEach((p) => {
          if (p.value === null || p.value === undefined) return;
          const u = p.seriesName.includes("利用率") ? "%" : " t";
          // 计算得到的浮点数最多保留 3 位小数（v1.8.8 全站统一）
          s += `${p.marker}${p.seriesName}：<b>${Number(p.value).toFixed(3)}</b>${u}<br>`;
        });
        return s;
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    grid: { left: 4, right: 24, top: 56, bottom: 2, containLabel: true },
    xAxis: catAxis(labels, rows.length > 24 ? 2 : "auto"),
    yAxis: [
      { ...valAxis("t"), position: "left", min: 0 },
      { ...valAxis("%"), position: "right", min: 0, splitLine: { show: false } },
    ],
    series: [
      {
        name: "总用水量（t）",
        type: "bar",
        data: total,
        barMaxWidth: 16,
        itemStyle: { color: "#387bff", opacity: 0.75, borderRadius: [2, 2, 0, 0] },
      },
      {
        name: "成本水用量（t）",
        type: "bar",
        data: cost,
        barMaxWidth: 16,
        itemStyle: { color: "#bd7e00", opacity: 0.75, borderRadius: [2, 2, 0, 0] },
      },
      {
        name: "水利用率（%）",
        type: "line",
        yAxisIndex: 1,
        data: util,
        connectNulls: false,
        smooth: true,
        symbol: "circle",
        symbolSize: 5,
        lineStyle: { width: 2, color: UNIT_COLOR },
        itemStyle: { color: UNIT_COLOR, borderColor: "#ffffff", borderWidth: 1.5 },
      },
    ],
  } as EChartsOption;
}

/**
 * 单箱变动费用主图：实际值折线 + 「每月标准变动费用」水平虚线。
 *
 * ⚠ 标准值未标定（null）时**不画那条线**。画成 0 会得到
 *   「实际费用远高于标准 0.00 元/箱」的假结论 —— 与本项目「缺数绝不补 0」同一条铁律。
 * ⚠ 算料不齐（缺单价 / 缺产量）时整段为空，界面必须把 `blockers` 显示出来，
 *   否则现场只看到一张空图，会怀疑系统坏了。
 */
export function costPerCaseOption(
  labels: string[],
  perCase: (number | null)[],
  standard: number | null,
  opts: { labelInterval?: number | "auto" } = {},
): EChartsOption {
  const series: Record<string, unknown>[] = [
    {
      name: "单箱变动费用（元/箱）",
      type: "line",
      data: perCase,
      connectNulls: false,
      smooth: true,
      symbol: "circle",
      symbolSize: 6,
      lineStyle: { width: 2.4, color: C.blue },
      itemStyle: { color: C.blue, borderColor: "#ffffff", borderWidth: 1.5 },
      areaStyle: { color: C.blue, opacity: 0.1 },
    },
  ];
  if (standard !== null && standard > 0) {
    series[0].markLine = {
      silent: true,
      symbol: "none",
      lineStyle: { color: C.red, type: [6, 4], width: 1.6 },
      data: [{ yAxis: standard }],
      label: {
        formatter: `标准 ${standard} 元/箱`,
        color: C.red,
        fontSize: 11,
        position: "insideEndTop",
        fontFamily: FONT,
      },
    };
  }

  return {
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          marker: string;
          seriesName: string;
          value: number | null;
          axisValue: string;
        }>;
        const v = arr[0]?.value;
        return (
          `<b style="color:${C.text}">${arr[0]?.axisValue ?? ""}</b><br>` +
          `${arr[0]?.marker ?? ""}单箱变动费用：<b>${v ?? "--"}</b> 元/箱` +
          (standard !== null
            ? `<br><span style="color:${C.red}">标准：${standard} 元/箱</span>`
            : "")
        );
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    grid: { left: 4, right: 12, top: 56, bottom: 2, containLabel: true },
    xAxis: catAxis(labels, opts.labelInterval ?? "auto"),
    yAxis: [{ ...valAxis("元/箱"), min: 0 }],
    series,
  } as EChartsOption;
}

/**
 * 区间能源趋势图（用量查询页用）：电 / 水 / 汽 各一条，用户勾选哪几条画哪几条。
 *
 * ⚠ 三种能源单位不同（kWh 与 t 差着数量级），**共轴会把水/汽压成贴地直线**，
 *   所以每种能源一根轴、依次向右偏移；只勾一条时退回单轴。
 */
export interface EnergyUsageSeries {
  key: string;
  name: string;
  unit: string;
  color: string;
  data: (number | null)[];
  /** 该能源在当前口径下根本没有数据（如选单线时的水/汽） */
  emptyHint?: string;
  /** 图表形态：用量/单耗用线，产量用柱（v1.8.1） */
  type?: 'line' | 'bar';
  /**
   * v1.13.4：标准单耗参考线（kWh/标箱）—— 仅电的单耗序列会带。
   * 画在该序列**同一根纵轴**上的橙色虚线（markLine），与单耗曲线颜色区分；
   * null / 缺省 = 未标定，不画。
   */
  standard?: number | null;
}

export function energyUsageOption(
  labels: string[],
  series: EnergyUsageSeries[],
  opts: { labelInterval?: number | "auto"; keepEmpty?: boolean } = {},
): EChartsOption {
  // keepEmpty：保留全空序列（HTML 报告导出用）—— 某段时间停产时单耗全为 null，
  // 被过滤掉会把标准虚线一起删掉；界面看数时仍过滤，避免整片空图例。
  const shown = opts.keepEmpty
    ? series
    : series.filter((s) =>
        s.data.some((v) => v !== null && v !== undefined),
      );
  // ⚠ 带标准线的轴必须把 max 抬到盖过标准值（留 15% 余量）：现场实际单耗
  //   可能远低于标准（如实际 ~0.15、标准 0.52），轴按数据自适应到 0—0.35 时
  //   markLine 会画在网格外，看起来就是「没有虚线」（生产实测 2026-12-22）。
  const axisWithStandard = (s: EnergyUsageSeries | undefined) =>
    s?.standard !== null && s?.standard !== undefined
      ? {
          max: (v: { max: number }) => Math.max(v.max, Number(s.standard) * 1.15),
        }
      : {};
  // 序列与轴**一一对应**（第 i 条序列用第 i 根轴）。
  // 之前写成 `i === 0 ? 0 : i + 1`，第二条序列指向了不存在的 yAxis，
  // ECharts 直接抛 `yAxis "0" not found` —— 而且它是在 ChartPanel 的 mounted 里抛的，
  // 会中断整棵子树的挂载，症状却是「下面表格的列全没了」，完全看不出关联。

  return {
    tooltip: {
      ...tip(),
      formatter: (ps: unknown) => {
        const arr = ps as Array<{
          marker: string;
          seriesName: string;
          value: number | null;
          axisValue: string;
        }>;
        let s = `<b style="color:${C.text}">${arr[0]?.axisValue ?? ""}</b><br>`;
        arr.forEach((p) => {
          s += `${p.marker}${p.seriesName}：<b>${p.value ?? "--"}</b><br>`;
        });
        return s;
      },
    },
    legend: {
      show: true,
      right: 0,
      top: 0,
      itemWidth: 8,
      itemHeight: 8,
      icon: "roundRect",
      textStyle: { color: C.slate, fontSize: 12, fontFamily: FONT },
    },
    // 每多一根右轴多留 56px
    grid: {
      left: 4,
      right: 12 + Math.max(0, shown.length - 1) * 56,
      // 与「区间用电趋势」同高：顶部留够图例 + 纵轴单位，右侧轴的 name 不再被图例遮挡
      top: 56,
      bottom: 2,
      containLabel: true,
    },
    xAxis: catAxis(labels, opts.labelInterval ?? "auto"),
    yAxis: [
      { ...valAxis(shown[0]?.unit ?? ""), position: "left", min: 0, ...axisWithStandard(shown[0]) },
      ...shown.slice(1).map((s, i) => ({
        ...valAxis(s.unit),
        position: "right" as const,
        offset: (i + 1) * 56,
        min: 0,
        splitLine: { show: false },
        ...axisWithStandard(s),
      })),
    ],
    series: shown.map((s, i) => ({
      name: `${s.name}（${s.unit}）`,
      type: s.type ?? "line",
      yAxisIndex: i,
      data: s.data,
      connectNulls: false,
      smooth: s.type === "bar" ? false : true,
      symbol: "circle" as const,
      symbolSize: 5,
      barMaxWidth: 22,
      lineStyle: { width: 2.2, color: s.color },
      itemStyle: { color: s.color, borderColor: "#ffffff", borderWidth: 1.5, opacity: s.type === "bar" ? 0.75 : 1 },
      areaStyle: s.type === "bar" ? undefined : { color: s.color, opacity: 0.1 },
      // v1.13.4：标准单耗参考线 —— markLine 落在所属序列自己的纵轴上
      // （与单耗同轴，可直接对比），橙色虚线与紫罗兰单耗曲线区分；
      // 线端标注「标准 X.XXX」，未标定（null）时不画。
      ...(s.standard !== null && s.standard !== undefined
        ? {
            markLine: {
              silent: true,
              symbol: "none",
              lineStyle: { type: "dashed" as const, width: 1.6, color: STANDARD_COLOR },
              label: {
                formatter: `标准 ${Number(s.standard).toFixed(3)}`,
                position: "insideEndTop" as const,
                color: STANDARD_COLOR,
                fontSize: 11,
                fontFamily: FONT,
              },
              data: [{ yAxis: Number(s.standard) }],
            },
          }
        : {}),
    })),
  } as EChartsOption;
}
