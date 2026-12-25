<script setup lang="ts">
/**
 * ReportView —— 能源报表（v1.13.5 日报；v1.14.0 日/月/年报 + 图表 + HTML 导出）
 * 按粒度逐周期：各线用电 / 产量 / 电单耗 + 线别小计（含瓶胚 / 吹瓶机电表）
 * + 辅机分项（含标准对比）+ 全厂总用电 / 水（含水利用率）/ 汽 / 产量与单耗。
 *
 * 口径（后端 /api/admin/report/daily-energy）：
 *   · 生产日 06:00—次日 06:00，from/to 是起始日期；granularity = day / month / year；
 *   · 已结算周期读汇总（含估算值），当期自动现算，与数据中心同口径；
 *   · 单耗：电 kWh/标箱，水 / 汽 kg/标箱；水利用率 = 成本水 × 0.65 ÷ 总用水 × 100%；
 *   · 单耗为 null = 产量缺 / 0，不算出来；缺数格显示 -- 不补 0。
 *
 * 导出：CSV（与页面同列同文本）与 **HTML 可视化报告**（自包含：内嵌当前页面
 * 加载的 echarts 运行时 + 同一数据源的三张图，离线可看）。
 */
import { computed, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { adminApi } from '@eep/shared';
import type { DailyEnergyReport, DailyReportAux } from '@eep/shared';
import type { TableColumn as LocalColumn } from '@/components/table-types';
import { energyUsageOption } from '@/utils/charts';
import PageHeader from '@/components/PageHeader.vue';
import TablePage from '@/components/TablePage.vue';

type Granularity = 'day' | 'month' | 'year';
const granularity = ref<Granularity>('day');
const GRAN_LABEL: Record<Granularity, string> = { day: '日报（按生产日）', month: '月报', year: '年报' };

const range = ref<[string, string]>(defaultRange());
const loading = ref(false);
const report = ref<DailyEnergyReport | null>(null);

function defaultRange(): [string, string] {
  const fmt = (d: Date) =>
    `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  const to = new Date();
  const from = new Date(to.getTime() - 6 * 86400000);
  return [fmt(from), fmt(to)];
}

async function load() {
  if (!range.value?.[0] || !range.value?.[1]) {
    ElMessage.warning('请选择日期范围');
    return;
  }
  loading.value = true;
  try {
    report.value = await adminApi.getDailyEnergyReport({
      from: range.value[0],
      to: range.value[1],
      granularity: granularity.value
    });
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    loading.value = false;
  }
}

/** 动态列：日期（固定左）+ 各线三列 + 线别小计 + 辅机分项（v1.14.0）+ 小计 / 全厂列 */
const columns = computed<LocalColumn[]>(() => {
  const r = report.value;
  if (!r) return [];
  const list: LocalColumn[] = [
    { prop: 'day', label: r.granularity === 'day' ? '生产日' : r.granularity === 'month' ? '月份' : '年份', width: 110, mono: true }
  ];
  for (const ln of r.lines) {
    list.push(
      { prop: `lines.${ln.code}.kwh`, label: `${ln.name}用电(kWh)`, width: 120, mono: true, align: 'right' },
      { prop: `lines.${ln.code}.output`, label: `${ln.name}产量(标箱)`, width: 125, mono: true, align: 'right' },
      { prop: `lines.${ln.code}.unitKwh`, label: `${ln.name}电单耗`, width: 110, mono: true, align: 'right' }
    );
  }
  list.push(
    { prop: 'lineKwhSubtotal', label: '线别用电小计(kWh)', width: 140, mono: true, align: 'right' },
    { prop: 'lineOutputSubtotal', label: '线别产量小计(标箱)', width: 145, mono: true, align: 'right' },
    // ── 辅机分项（v1.14.0）：瓶胚只计电量；冰水 / 高低压单耗 = 用量 ÷ 全厂产量 ──
    { prop: 'aux.preformKwh', label: '瓶胚用电(kWh)', width: 120, mono: true, align: 'right' },
    { prop: 'aux.iceKwh', label: '冰水用电(kWh)', width: 120, mono: true, align: 'right' },
    {
      prop: 'aux.iceUnitKwh',
      label: '冰水单耗(实际/标准)',
      width: 150,
      mono: true,
      align: 'right',
      formatter: (row) => unitWithStd(row, 'iceUnitKwh', r.auxStandards.ice)
    },
    { prop: 'aux.airKwh', label: '高低压用电(kWh)', width: 130, mono: true, align: 'right' },
    {
      prop: 'aux.airUnitKwh',
      label: '高低压单耗(实际/标准)',
      width: 160,
      mono: true,
      align: 'right',
      formatter: (row) => unitWithStd(row, 'airUnitKwh', r.auxStandards.air)
    },
    { prop: 'auxKwh', label: '辅机用电小计(kWh)', width: 140, mono: true, align: 'right' },
    {
      prop: 'aux.auxAllUnitKwh',
      label: '辅机整体单耗(实际/标准)',
      width: 170,
      mono: true,
      align: 'right',
      formatter: (row) => unitWithStd(row, 'auxAllUnitKwh', r.auxStandards.auxAll)
    },
    { prop: 'totalKwh', label: '全厂总用电(kWh)', width: 140, mono: true, align: 'right' },
    { prop: 'waterT', label: '全厂用水(t)', width: 120, mono: true, align: 'right' },
    { prop: 'costWaterT', label: '成本水(t)', width: 110, mono: true, align: 'right' },
    { prop: 'waterUtilization', label: '水利用率(%)', width: 120, mono: true, align: 'right' },
    { prop: 'steamT', label: '全厂用汽(t)', width: 120, mono: true, align: 'right' },
    { prop: 'totalOutput', label: '全厂产量(标箱)', width: 130, mono: true, align: 'right' },
    { prop: 'totalUnitKwh', label: '全厂电单耗(kWh/标箱)', width: 160, mono: true, align: 'right' },
    { prop: 'waterUnitKg', label: '水单耗(kg/标箱)', width: 140, mono: true, align: 'right' },
    { prop: 'steamUnitKg', label: '汽单耗(kg/标箱)', width: 140, mono: true, align: 'right' },
    { prop: 'quality', label: '数据质量', width: 120, slot: 'col-quality' }
  );
  return list;
});

const tableData = computed(() => report.value?.days ?? []);

function fmtCell(row: Record<string, unknown>, prop: string): string {
  const v = prop.split('.').reduce<unknown>((o, k) => (o == null ? o : (o as Record<string, unknown>)[k]), row);
  if (v === null || v === undefined) return '--';
  if (v === 'ok') return '完整';
  if (v === 'partial') return '部分缺数';
  if (v === 'estimated') return '含估算';
  if (v === 'missing') return '无数据';
  return String(v);
}

/**
 * 「实际 / 标准」单耗格：两个都可能缺（未标定 / 产量 0），各自显示 --，不补 0。
 * 标准 = 车间/辅机标准单耗配置（kWh/标箱）；瓶胚没有单耗列（产量未接入）。
 */
function unitWithStd(row: unknown, field: string, std: number | null | undefined): string {
  const aux = (row as { aux?: Record<string, number | null> | null })?.aux ?? {};
  const v = aux[field];
  const f = (x: number | null | undefined) => (x === null || x === undefined ? '--' : String(x));
  return `${f(v)} / ${f(std ?? null)}`;
}

/** 导出 CSV（与页面同数据同列；缺数格为空，不是 0；带 BOM 防 Excel 乱码） */
function exportCsv() {
  const r = report.value;
  if (!r || !r.days.length) {
    ElMessage.warning('当前没有可导出的数据');
    return;
  }
  const cols = columns.value;
  const head = cols.map((c) => c.label.replace(/,/g, '，'));
  const lines = [head.join(',')];
  for (const row of r.days as unknown as Record<string, unknown>[]) {
    // formatter 列（「实际 / 标准」单耗格）与表格同一套文本，避免导出和页面不一致
    lines.push(cols.map((c) => (c.formatter ? c.formatter(row) : fmtCell(row, String(c.prop)))).join(','));
  }
  const csv = '﻿' + lines.join('\r\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = `能源${GRAN_LABEL[granularity.value]}_${r.from}_${r.to}.csv`;
  a.click();
  URL.revokeObjectURL(url);
  ElMessage.success('已导出 CSV（缺数格为空，不是 0）');
}

/* ════════ HTML 导出的图表分节（页面不画图 —— 线别太多，界面只保留文本表）════════
 * 结构：全厂概览一节 + 各线各自一节 + 辅机各分项各自一节；
 * 每节单一主题曲线，辅机分项的单耗线带标准虚线（与配置同源）。 */
interface ExportSection {
  title: string;
  option: ReturnType<typeof energyUsageOption>;
}

/**
 * 把 option 里函数形式的 yAxis.max（轴抬升）替换成**数值**。
 *
 * ⚠ 导出 HTML 用 JSON.stringify 序列化配置 —— 函数会被静默丢弃，导出文件里
 *   轴没有抬升，标准值高于数据 max 时标准虚线被裁剪「消失」（全厂 0.560 /
 *   四线 0.060 / 冰水 0.055 均因此不可见；高低压 0.147 恰好被钳在顶边才看似存在）。
 * 数据 max 在前端已知，直接算好数值下发。
 */
function withNumericAxisMax(option: ReturnType<typeof energyUsageOption>): ReturnType<typeof energyUsageOption> {
  // ⚠ energyUsageOption 的**输出序列不携带 standard 属性**——标准只以 markLine
  //   的形式存在（data[0].yAxis）。从 markLine 读回标准值，再把函数 max 换成数值。
  const series = (option?.series ?? []) as {
    yAxisIndex?: number;
    data?: (number | null)[];
    markLine?: { data?: { yAxis?: number }[] };
  }[];
  for (const s of series) {
    const std = s.markLine?.data?.[0]?.yAxis;
    if (std === null || std === undefined) continue;
    const vals = (s.data ?? []).filter((v): v is number => typeof v === 'number');
    const dataMax = vals.length ? Math.max(...vals) : 0;
    const yAxis = (option.yAxis as { max?: number | ((v: { max: number }) => number) }[] | undefined)?.[
      s.yAxisIndex ?? 0
    ];
    if (yAxis) yAxis.max = Math.max(dataMax, std * 1.15);
  }
  return option;
}

function buildExportSections(r: DailyEnergyReport): ExportSection[] {
  const labels = r.days.map((d) => d.day);
  const sections: ExportSection[] = [];
  const kwhColor = '#1664ff';
  const outColor = '#2a814b';
  const unitColor = '#722ed1';
  // 现场口径（2026-12-25）：用电一律曲线，只有产量用柱状图；
  // 单耗线带该口径的标准虚线（未标定不画）
  const usageSeries = (name: string, data: (number | null)[]) => ({
    key: 'kwh',
    name: `${name}用电量`,
    unit: 'kWh',
    color: kwhColor,
    data,
    type: 'line' as const
  });
  const outputSeries = (data: (number | null)[]) => ({
    key: 'output',
    name: '产量',
    unit: '标箱',
    color: outColor,
    data,
    type: 'bar' as const
  });
  const unitSeries = (name: string, data: (number | null)[], standard: number | null | undefined) => ({
    key: 'unit',
    name: `${name}单耗`,
    unit: 'kWh/标箱',
    color: unitColor,
    data,
    standard: standard ?? null
  });

  // 全厂概览：只有用电概括 —— 用电曲线 + 产量柱 + 电单耗线（车间标准虚线）
  sections.push({
    title: '全厂用电概览',
    option: withNumericAxisMax(energyUsageOption(labels, [
      usageSeries('全厂', r.days.map((d) => d.totalKwh)),
      outputSeries(r.days.map((d) => d.totalOutput)),
      unitSeries('全厂电', r.days.map((d) => d.totalUnitKwh), r.workshopStandard)
    ], { keepEmpty: true }))
  });

  // 各产线：一线相关信息曲线图 …… 用电曲线 + 产量柱 + 电单耗线（该线标准虚线）
  for (const ln of r.lines) {
    sections.push({
      title: `${ln.name}相关信息曲线图`,
      option: withNumericAxisMax(energyUsageOption(labels, [
        usageSeries(ln.name, r.days.map((d) => d.lines[ln.code]?.kwh ?? null)),
        outputSeries(r.days.map((d) => d.lines[ln.code]?.output ?? null)),
        unitSeries(ln.name, r.days.map((d) => d.lines[ln.code]?.unitKwh ?? null), ln.standard)
      ], { keepEmpty: true }))
    });
  }

  // 水耗单独呈现：水利用率、水用量（曲线）、产量（柱）、水单耗
  // （水单耗 =（总用水 − 成本水）× 1000 ÷ 标箱，与水计量页同口径）
  sections.push({
    title: '水耗相关信息曲线图',
    option: withNumericAxisMax(energyUsageOption(labels, [
      { key: 'util', name: '水利用率', unit: '%', color: '#1664ff', data: r.days.map((d) => d.waterUtilization ?? null) },
      { key: 'usage', name: '水用量', unit: 't', color: '#387bff', data: r.days.map((d) => d.waterT) },
      { key: 'output', name: '产量', unit: '标箱', color: outColor, data: r.days.map((d) => d.totalOutput), type: 'bar' },
      { key: 'unit', name: '水单耗', unit: 'kg/标箱', color: unitColor, data: r.days.map((d) => d.waterUnitKg), standard: r.waterStandard ?? null }
    ], { keepEmpty: true }))
  });

  // 汽耗单独呈现：汽用量（曲线）、汽单耗（曲线）、产量（柱）
  sections.push({
    title: '汽耗相关信息曲线图',
    option: withNumericAxisMax(energyUsageOption(labels, [
      { key: 'usage', name: '汽用量', unit: 't', color: '#bd7e00', data: r.days.map((d) => d.steamT) },
      { key: 'output', name: '产量', unit: '标箱', color: outColor, data: r.days.map((d) => d.totalOutput), type: 'bar' },
      { key: 'unit', name: '汽单耗', unit: 'kg/标箱', color: unitColor, data: r.days.map((d) => d.steamUnitKg), standard: r.steamStandard ?? null }
    ], { keepEmpty: true }))
  });

  // 辅机各分项：瓶胚（只计电量，无单耗）；冰水 / 高低压 / 整体（用电曲线 + 单耗线带标准虚线）
  const auxDefs: {
    title: string;
    kwhKey: keyof DailyReportAux;
    kwhLabel: string;
    unitKey?: keyof DailyReportAux;
    unitLabel?: string;
    std?: number | null;
  }[] = [
    { title: '辅机-瓶胚相关信息曲线图', kwhKey: 'preformKwh', kwhLabel: '瓶胚' },
    { title: '辅机-冰水相关信息曲线图', kwhKey: 'iceKwh', kwhLabel: '冰水', unitKey: 'iceUnitKwh', unitLabel: '冰水', std: r.auxStandards.ice },
    { title: '辅机-高低压相关信息曲线图', kwhKey: 'airKwh', kwhLabel: '高低压', unitKey: 'airUnitKwh', unitLabel: '高低压', std: r.auxStandards.air },
    { title: '辅机整体(冰水+高低压)相关信息曲线图', kwhKey: 'auxAllKwh', kwhLabel: '辅机整体', unitKey: 'auxAllUnitKwh', unitLabel: '辅机整体', std: r.auxStandards.auxAll }
  ];
  for (const def of auxDefs) {
    const series: Parameters<typeof energyUsageOption>[1] = [
      usageSeries(def.kwhLabel, r.days.map((d) => d.aux?.[def.kwhKey] ?? null)),
      // 辅机单耗的分母是全厂产量 —— 把产量柱一并给出（现场反馈：辅机产量丢失）
      outputSeries(r.days.map((d) => d.totalOutput))
    ];
    const unitKey = def.unitKey;
    if (unitKey) {
      series.push({
        key: 'unit',
        name: def.unitLabel ?? '',
        unit: 'kWh/标箱',
        color: unitColor,
        data: r.days.map((d) => d.aux?.[unitKey] ?? null),
        standard: def.std ?? null
      });
    }
    sections.push({ title: def.title, option: withNumericAxisMax(energyUsageOption(labels, series)) });
  }
  return sections;
}

/* ════════ HTML 可视化导出（自包含：内嵌 echarts 运行时）════════ */
/**
 * 取 echarts ESM 构建源码内嵌进导出的 HTML（自包含、离线可看）。
 *
 * ⚠ 三次踩坑（生产实测 2026-12-25）：
 *   ① echarts 是动态 import 的代码分块，不出现在 `<script src>` 标签里，按 DOM
 *      标签找源码永远找不到 → 退回 CDN，现场无外网打开整页图表空白；
 *   ② resource timing 取到的 chunk 是 vite 打包产物，export 面不确定，不能用；
 *   ③ `?raw` 导入 `echarts/dist/echarts.min.js` 实际拿到的是 **ESM 构建**
 *      （尾部含 `export{...}`）——放进普通 `<script>` 是语法错误，整段脚本失效，
 *      表现为「打开数据空白，没有任何显示」。
 * 方案：ESM 源码放进 **`<script type="module">`**（其中 export 合法），在
 * module 尾部把 `init` 挂到 `window.__echarts`，初始化代码读该全局；
 * `?raw` 失败才退回 CDN 的 UMD 构建（挂 `window.echarts`）。
 */
async function echartsSource(): Promise<string> {
  try {
    const mod = (await import('echarts/dist/echarts.min.js?raw')) as { default: string };
    if (mod?.default) return mod.default;
  } catch {
    /* CDN 兜底 */
  }
  return '';
}

function downloadText(text: string, filename: string, mime = 'text/html;charset=utf-8') {
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

async function exportHtml() {
  const r = report.value;
  if (!r || !r.days.length) {
    ElMessage.warning('当前没有可导出的数据');
    return;
  }
  const cols = columns.value;
  const rowsHtml = (r.days as unknown as Record<string, unknown>[]).map(
    (row) =>
      `<tr>${cols
        .map((c) => {
          const v = c.formatter ? c.formatter(row) : fmtCell(row, String(c.prop));
          return `<td${c.mono ? ' class="num"' : ''}>${v}</td>`;
        })
        .join('')}</tr>`
  ).join('\n');
  const headHtml = cols.map((c) => `<th>${c.label}</th>`).join('');

  const echartsJs = await echartsSource();
  const sections = buildExportSections(r);
  const optionsJson = JSON.stringify(sections.map((sec) => sec.option));
  // 初始化代码：ESM 内嵌时 init 挂在 window.__echarts；CDN UMD 时挂在 window.echarts
  const initSnippet = `
document.querySelectorAll('.chart').forEach((el, i) => {
  const ec = window.__echarts || window.echarts;
  if (!ec) return;
  const chart = ec.init(el);
  chart.setOption(OPTIONS[i]);
  window.addEventListener('resize', () => chart.resize());
});`;

  const echartsTag = echartsJs
    ? `<script>const OPTIONS = ${optionsJson};<\/script>
<script type="module">
${echartsJs}
window.__echarts = typeof init !== 'undefined' ? { init } : undefined;
${initSnippet}
<\/script>`
    : `<script>const OPTIONS = ${optionsJson};<\/script>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"><\/script>
<script>${initSnippet}<\/script>`;

  const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>能源${GRAN_LABEL[granularity.value]} ${r.from} ~ ${r.to}</title>
<style>
  body { font-family: "PingFang SC","Microsoft YaHei",sans-serif; margin: 24px; color: #1d2129; background: #f7f9fb; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .meta { color: #86909c; font-size: 12px; margin-bottom: 16px; }
  .card { background: #fff; border-radius: 8px; padding: 16px; margin-bottom: 16px; box-shadow: 0 1px 4px rgba(0,0,0,.06); }
  .card h3 { font-size: 15px; margin: 0 0 12px; }
  .chart { width: 100%; height: 340px; }
  .table-wrap { overflow: auto; max-height: 70vh; }
  table { border-collapse: collapse; font-size: 12px; white-space: nowrap; }
  th, td { border: 1px solid #eaedf1; padding: 6px 10px; text-align: right; }
  th { background: #f2f5f9; position: sticky; top: 0; }
  th:first-child, td:first-child { text-align: left; position: sticky; left: 0; background: #f7f9fb; }
  td.num { font-family: Consolas, Menlo, monospace; }
  tr:hover td { background: #f2f7ff; }
  .note { color: #86909c; font-size: 12px; }
</style>
</head>
<body>
<h1>能源${GRAN_LABEL[granularity.value]}（${r.from} ~ ${r.to}）</h1>
<div class="meta">${r.note ?? ''}<br>导出时间：${new Date().toLocaleString('zh-CN')}</div>
${sections.map((sec, i) => `
<div class="card"><h3>${sec.title}</h3><div class="chart" id="chart-${i}"></div></div>`).join('\n')}
<div class="card"><h3>数据明细</h3><div class="table-wrap"><table>
<thead><tr>${headHtml}</tr></thead>
<tbody>
${rowsHtml}
</tbody>
</table></div></div>
${echartsTag}
</body>
</html>`;

  downloadText(html, `能源${GRAN_LABEL[granularity.value]}_${r.from}_${r.to}.html`);
  ElMessage.success('已导出 HTML 可视化报告（可直接浏览器打开，离线可看）');
}

const tableFetch = async () => ({
  list: tableData.value,
  total: tableData.value.length,
  page: 1,
  pageSize: tableData.value.length || 1
});
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" plain @click="exportHtml">
          <el-icon><DataAnalysis /></el-icon>&nbsp;导出 HTML 报告
        </el-button>
        <el-button type="primary" plain @click="exportCsv">
          <el-icon><Download /></el-icon>&nbsp;导出 CSV
        </el-button>
      </template>
    </PageHeader>

    <el-card shadow="never" class="mb-16">
      <div class="query-row">
        <span class="label">报表类型</span>
        <el-radio-group v-model="granularity" @change="load">
          <el-radio-button value="day">日报（按生产日）</el-radio-button>
          <el-radio-button value="month">月报</el-radio-button>
          <el-radio-button value="year">年报</el-radio-button>
        </el-radio-group>
        <span class="label">日期范围</span>
        <el-date-picker
          v-model="range"
          type="daterange"
          value-format="YYYY-MM-DD"
          range-separator="至"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          :clearable="false"
          style="width: 280px"
        />
        <el-button type="primary" :loading="loading" @click="load">查询</el-button>
        <span class="hint">{{ report?.note }}</span>
      </div>
    </el-card>

    <el-card shadow="never">
      <TablePage
        :columns="columns"
        :fetch="tableFetch"
        :extra-query="{ from: range[0], to: range[1], granularity, buckets: tableData.length }"
        :page-size="100"
      >
        <template #col-quality="{ row }">
          <el-tag
            :type="row.quality === 'ok' ? 'success' : row.quality === 'missing' ? 'danger' : 'warning'"
            size="small"
          >
            {{ fmtCell(row, 'quality') }}
          </el-tag>
        </template>
      </TablePage>
    </el-card>
  </div>
</template>

<style scoped lang="scss">
.mb-16 { margin-bottom: 16px; }
.query-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.label { font-size: 13px; color: var(--el-text-color-regular); }
.hint { font-size: 12px; color: var(--el-text-color-secondary); }
</style>
