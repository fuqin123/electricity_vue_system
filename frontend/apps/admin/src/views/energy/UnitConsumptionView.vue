<script setup lang="ts">
/**
 * UnitConsumptionView —— 水 / 汽单耗分析（v1.8.8）
 *
 * 为什么单独一页：用水量页只保留小时用量；单耗是「用量 ÷ 产量」的派生指标，
 * 还涉及每天 11:30 才采集的成本水，混在用量页会让人分不清「用量」和「单耗」。
 *
 * 口径：
 *   · 汽单耗 = 总用汽量(t) × 1000 ÷ 标箱产量（kg/箱）
 *   · 水单耗 = (总用水量(t) − 成本水用量(t)) × 1000 ÷ 标箱产量（kg/箱）
 *   · 成本水当天未采集 → 当天单耗为 null，不拿总用水量硬算
 *   · 只支持日 / 月：成本水没有小时数据，小时单耗没有分母
 */
import { computed, onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { energyApi, type UnitConsumptionResult } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import StatCard from '@/components/StatCard.vue';
import ChartPanel from '@/components/ChartPanel.vue';
import { unitConsumptionOption } from '@/utils/charts';

type UnitEnergy = 'water' | 'steam';
type UnitGran = 'day' | 'month';

function fmtDate(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function rangeFor(gran: UnitGran): [string, string] {
  const now = new Date();
  const p = (n: number) => String(n).padStart(2, '0');
  const from =
    gran === 'day'
      ? `${now.getFullYear()}-${p(now.getMonth() + 1)}-01`
      : `${now.getFullYear()}-01-01`;
  return [from, fmtDate(now)];
}

const energy = ref<UnitEnergy>('water');
const granularity = ref<UnitGran>('day');
const range = ref<[string, string]>(rangeFor('day'));
const loading = ref(false);
const data = ref<UnitConsumptionResult | null>(null);

function fmt(v: number | null | undefined): string {
  return v === null || v === undefined ? '--' : v.toFixed(3);
}

function sum(values: (number | null)[] | undefined): number | null {
  if (!values || !values.some((v) => v !== null)) return null;
  return values.reduce<number>((a, v) => a + (v ?? 0), 0);
}

const rows = computed(() => {
  const d = data.value;
  if (!d) return [];
  return d.labels
    .map((label, i) => {
      const usage = d.usageT[i] ?? null;
      const cost = d.costWaterT[i] ?? null;
      const net =
        usage === null ? null : d.energy === 'water' ? (cost === null ? null : usage - cost) : usage;
      return {
        label,
        usage,
        cost,
        net,
        output: d.outputCases[i] ?? null,
        unit: d.unitKg[i] ?? null
      };
    })
    .reverse();
});

const usageTotal = computed(() => sum(data.value?.usageT));
const costTotal = computed(() => (energy.value === 'water' ? sum(data.value?.costWaterT) : null));
const outputTotal = computed(() => sum(data.value?.outputCases));
const option = computed(() =>
  data.value
    ? unitConsumptionOption(
        data.value.labels,
        data.value.usageT,
        data.value.unitKg,
        energy.value === 'water' ? '#387bff' : '#bd7e00'
      )
    : null
);

function onEnergyChange() {
  range.value = rangeFor(granularity.value);
  void load();
}

function onGranularityChange() {
  range.value = rangeFor(granularity.value);
  void load();
}

async function load() {
  if (!range.value?.[0] || !range.value?.[1]) {
    ElMessage.warning('请选择起止日期');
    return;
  }
  loading.value = true;
  try {
    data.value = await energyApi.getUnitConsumption({
      energy: energy.value,
      granularity: granularity.value,
      from: range.value[0],
      to: range.value[1]
    });
  } catch (e) {
    ElMessage.error((e as Error).message);
    data.value = null;
  } finally {
    loading.value = false;
  }
}

onMounted(load);

const formula = computed(() =>
  energy.value === 'water'
    ? '水单耗 =（总用水量 − 成本水用量）× 1000 ÷ 标箱产量；成本水每天 11:30 采集上一日，缺失当天显示 --'
    : '汽单耗 = 总用汽量 × 1000 ÷ 标箱产量'
);
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-radio-group v-model="energy" size="small" @change="onEnergyChange">
          <el-radio-button value="water">水单耗</el-radio-button>
          <el-radio-button value="steam">汽单耗</el-radio-button>
        </el-radio-group>
      </template>
    </PageHeader>

    <el-card shadow="never" class="mb-16">
      <div class="query__row">
        <span class="query__label">粒度</span>
        <el-radio-group v-model="granularity" size="small" @change="onGranularityChange">
          <el-radio-button value="day">日</el-radio-button>
          <el-radio-button value="month">月</el-radio-button>
        </el-radio-group>
        <span class="query__label">起止日期</span>
        <el-date-picker
          v-model="range"
          type="daterange"
          value-format="YYYY-MM-DD"
          format="YYYY-MM-DD"
          range-separator="至"
          start-placeholder="开始日期"
          end-placeholder="结束日期"
          :clearable="false"
          style="width: 300px"
        />
        <el-button type="primary" size="small" :loading="loading" @click="load">查询</el-button>
      </div>
      <el-alert type="info" :closable="false" show-icon class="mt-12" :title="formula" />
    </el-card>

    <div class="stat-grid">
      <StatCard
        label="期间单耗"
        :value="fmt(data?.totalUnitKg)"
        unit="kg/箱"
        color="#722ed1"
        :loading="loading"
        foot="累计净用量 × 1000 ÷ 累计标箱"
      />
      <StatCard
        :label="`期间用${energy === 'water' ? '水' : '汽'}量`"
        :value="fmt(usageTotal)"
        unit="t"
        :color="energy === 'water' ? '#387bff' : '#bd7e00'"
        :loading="loading"
        foot="按生产日 / 生产月汇总"
      />
      <StatCard
        v-if="energy === 'water'"
        label="成本水抵扣"
        :value="fmt(costTotal)"
        unit="t"
        color="#bd7e00"
        :loading="loading"
        foot="外部接口每日 11:30 采集"
      />
      <StatCard
        label="期间产量"
        :value="fmt(outputTotal)"
        unit="标箱"
        color="#2a814b"
        :loading="loading"
        foot="产量缺失或为 0 时单耗显示 --"
      />
    </div>

    <ChartPanel
      :title="`${energy === 'water' ? '水' : '汽'}单耗趋势（kg/箱）`"
      :option="option"
      :height="320"
      class="mt-16"
    />

    <el-card shadow="never" class="mt-16">
      <template #header>
        <div class="card-head">
          <span>{{ energy === 'water' ? '水' : '汽' }}单耗明细</span>
          <span class="card-head__note">缺数 / 成本水未采集显示 <code>--</code>，不补 0</span>
        </div>
      </template>
      <el-table v-loading="loading" :data="rows" size="small" max-height="440" empty-text="暂无数据">
        <el-table-column prop="label" label="时段" min-width="130" />
        <el-table-column label="总用量（t）" min-width="120" align="right">
          <template #default="{ row }">{{ fmt(row.usage) }}</template>
        </el-table-column>
        <el-table-column v-if="energy === 'water'" label="成本水（t）" min-width="120" align="right">
          <template #default="{ row }">{{ fmt(row.cost) }}</template>
        </el-table-column>
        <el-table-column label="净用量（t）" min-width="120" align="right">
          <template #default="{ row }">{{ fmt(row.net) }}</template>
        </el-table-column>
        <el-table-column label="产量（标箱）" min-width="130" align="right">
          <template #default="{ row }">{{ fmt(row.output) }}</template>
        </el-table-column>
        <el-table-column label="单耗（kg/箱）" min-width="140" align="right">
          <template #default="{ row }">{{ fmt(row.unit) }}</template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<style scoped>
.query__row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.query__label {
  color: var(--el-text-color-regular);
  font-size: 13px;
}
.mt-12 {
  margin-top: 12px;
}
.mb-16 {
  margin-bottom: 16px;
}
.mt-16 {
  margin-top: 16px;
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.card-head__note {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
