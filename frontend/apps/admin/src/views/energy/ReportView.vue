<script setup lang="ts">
/**
 * ReportView —— 能源日报（v1.13.5）
 * 按生产日逐日：各线用电 / 产量 / 电单耗 + 线别小计（含瓶胚 / 吹瓶机电表）
 * + 辅机小计 + 全厂总用电 / 水 / 汽 / 产量与全厂电 / 水 / 汽单耗。
 *
 * 口径（后端 /api/admin/report/daily-energy）：
 *   · 生产日 06:00—次日 06:00，from/to 是生产日开始日期；
 *   · 已结算生产日读日汇总（含估算值），当日自动现算，与数据中心同口径；
 *   · 单耗：电 kWh/标箱，水 / 汽 kg/标箱（= t×1000÷标箱）；
 *   · 单耗为 null = 产量缺 / 0，不算出来；缺数格显示 -- 不补 0。
 */
import { computed, onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { adminApi, type DailyEnergyReport } from '@eep/shared';
import type { TableColumn as LocalColumn } from '@/components/table-types';
import PageHeader from '@/components/PageHeader.vue';
import TablePage from '@/components/TablePage.vue';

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
    report.value = await adminApi.getDailyEnergyReport({ from: range.value[0], to: range.value[1] });
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    loading.value = false;
  }
}

onMounted(load);

/** 动态列：日期（固定左）+ 各线三列 + 线别小计 + 辅机分项（v1.14.0）+ 小计 / 全厂列 */
const columns = computed<LocalColumn[]>(() => {
  const r = report.value;
  if (!r) return [];
  const list: LocalColumn[] = [
    { prop: 'day', label: '生产日', width: 110, mono: true }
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
    { prop: 'steamT', label: '全厂用汽(t)', width: 120, mono: true, align: 'right' },
    { prop: 'totalOutput', label: '全厂产量(标箱)', width: 130, mono: true, align: 'right' },
    { prop: 'totalUnitKwh', label: '全厂电单耗(kWh/标箱)', width: 160, mono: true, align: 'right' },
    { prop: 'waterUnitKg', label: '水单耗(kg/标箱)', width: 140, mono: true, align: 'right' },
    { prop: 'steamUnitKg', label: '汽单耗(kg/标箱)', width: 140, mono: true, align: 'right' },
    { prop: 'quality', label: '数据质量', width: 120, slot: 'col-quality' }
  );
  return list;
});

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
  a.download = `能源日报_${r.from}_${r.to}.csv`;
  a.click();
  URL.revokeObjectURL(url);
  ElMessage.success('已导出 CSV（缺数格为空，不是 0）');
}
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" plain @click="exportCsv">
          <el-icon><Download /></el-icon>&nbsp;导出 CSV
        </el-button>
      </template>
    </PageHeader>

    <el-card shadow="never" class="mb-16">
      <div class="query-row">
        <span class="label">生产日范围</span>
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
        :fetch="async () => ({ list: tableData, total: tableData.length, page: 1, pageSize: tableData.length || 1 })"
        :extra-query="{ from: range[0], to: range[1], buckets: tableData.length }"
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
