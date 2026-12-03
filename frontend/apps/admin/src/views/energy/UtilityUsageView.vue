<script setup lang="ts">
/**
 * UtilityUsageView —— 水 / 汽计量（车间总表口径）
 *
 * 水与汽在页面上是同一件事：只有车间总表、不能拆到产线、按区间查用量。
 * 所以两页共用本组件（WaterView / SteamView 只是传不同 energy 的薄壳）——
 * 原来两份拷贝各自演化，才会出现「汽计量页明细表恒为空」只在其中一页被发现（B-519）。
 *
 * ⚠ 本页**没有「按产线」筛选**：车间只有总表，任何「按产线的水/汽」都是折算出来的，
 *   不是计量出来的。要按线看只有电。
 *
 * v1.5.2：但「车间 → 用能类型 → 设备」三级还是要给 —— 碳水车间现在有
 *   「碳水市政水」和「车间进水」两块水表（蒸汽有一块），不区分的话
 *   界面上根本看不出查的是哪一块（见 `meter-categories` 树）。
 *   注意第三级给的是**计量点**而不是产线，两者语义完全不同。
 */
import { computed, ref } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { adminApi, energyApi, energyModel, int, type CostWaterResult, type UnitConsumptionResult, type PageQuery, type PageResult } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import StatCard from '@/components/StatCard.vue';
import ChartPanel from '@/components/ChartPanel.vue';
import TablePage from '@/components/TablePage.vue';
import type { TableColumn } from '@/components/table-types';
import { closedHourText, defaultRangeFor, usageQuickSpans, usageQuickStart, useEnergyUsage, type UsageRow } from '@/utils/energyUsage';
import { costWaterOption, unitConsumptionOption } from '@/utils/charts';
import { notImplemented } from '@/utils/pending';

const props = defineProps<{ energy: 'water' | 'steam' }>();

const {
  meta,
  range,
  granularity,
  loading,
  data,
  load,
  rows,
  outputs,
  outputUnit,
  unitValues,
  unitName,
  showUsage,
  showOutput,
  showUnit,
  totals,
  missingBuckets,
  emptyHint,
  chartOption,
  extraQuery,
  tree,
  treeLoading,
  workshop,
  usageType,
  node,
  typeOptions,
  selectionGroups,
  selectedMeters,
  selectionLabel
} = useEnergyUsage(props.energy);

const router = useRouter();
const isSteam = computed(() => props.energy === 'steam');
// v1.8.8：水页只看小时用量，单耗在「水单耗」模式里看；汽页保持原来的用量+产量+单耗
if (!isSteam.value) {
  granularity.value = 'hour';
  showOutput.value = false;
  showUnit.value = false;
}
const QUICK = usageQuickSpans();

/* ── 成本水利用率（v1.8.8，仅水页面）───────────────────
 * 成本水来自外部接口，只有每日一个数；因此这里固定日粒度，
 * 不展示产量 / 单耗，只给「总用水量 / 成本水用量 / 水利用率」三个数。
 */
const mode = ref<'usage' | 'cost' | 'unit'>('usage');
const costMode = computed(() => !isSteam.value && mode.value === 'cost');
const unitMode = computed(() => !isSteam.value && mode.value === 'unit');
const specialMode = computed(() => costMode.value || unitMode.value);
const costWater = ref<CostWaterResult | null>(null);
const costLoading = ref(false);
const collecting = ref(false);
const costLatest = computed(() => costWater.value?.latest ?? null);
const costRows = computed(() => [...(costWater.value?.rows ?? [])].reverse());
const costOption = computed(() => (costWater.value ? costWaterOption(costWater.value.rows) : null));
const costEmpty = computed(
  () => costMode.value && !costLoading.value && (costWater.value?.rows.length ?? 0) === 0
);

/* ── 水单耗（v1.8.8）──
 * 公式：(总用水量 − 成本水用量) × 1000 ÷ 标箱；成本水缺失当天显示 --。
 * 与成本水一样只有日数据，所以固定日粒度，不展示小时。
 */
const unitData = ref<UnitConsumptionResult | null>(null);
const unitLoading = ref(false);
const unitRows = computed(() => {
  const d = unitData.value;
  if (!d) return [];
  return d.labels
    .map((label, i) => {
      const usage = d.usageT[i] ?? null;
      const cost = d.costWaterT[i] ?? null;
      return {
        label,
        usage,
        cost,
        net: usage === null || cost === null ? null : usage - cost,
        output: d.outputCases[i] ?? null,
        unit: d.unitKg[i] ?? null
      };
    })
    .reverse();
});
const unitNetValues = computed<(number | null)[]>(() => {
  const d = unitData.value;
  if (!d) return [];
  return d.labels.map((_, i) => {
    const usage = d.usageT[i] ?? null;
    const cost = d.costWaterT[i] ?? null;
    // 减法可能带出浮点尾巴（如 100.10000000000001），统一收到 3 位小数
    return usage === null || cost === null ? null : Math.round((usage - cost) * 1000) / 1000;
  });
});
const unitNetTotal = computed(() => sumNullable(unitNetValues.value));
const unitCostTotal = computed(() => sumNullable(unitData.value?.costWaterT));
const unitOutputTotal = computed(() => sumNullable(unitData.value?.outputCases));
const unitOption = computed(() =>
  unitData.value
    ? unitConsumptionOption(
        unitData.value.labels,
        unitNetValues.value,
        unitData.value.unitKg,
        unitData.value.outputCases
      )
    : null
);
const unitEmpty = computed(
  () => unitMode.value && !unitLoading.value && (unitData.value?.labels.length ?? 0) === 0
);

function sumNullable(values: (number | null)[] | undefined): number | null {
  if (!values || !values.some((v) => v !== null)) return null;
  return values.reduce<number>((a, v) => a + (v ?? 0), 0);
}

function fmtCost(v: number | null | undefined): string {
  return v === null || v === undefined ? '--' : v.toFixed(3);
}

/** 成本水 / 水单耗按自然月展示：默认当前月 1 日 → 今天 */
function costMonthRange(): [string, string] {
  const now = new Date();
  const p = (n: number) => String(n).padStart(2, '0');
  return [
    `${now.getFullYear()}-${p(now.getMonth() + 1)}-01 00:00`,
    `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())} 23:59`
  ];
}

async function loadCostWater() {
  costLoading.value = true;
  try {
    costWater.value = await energyApi.getCostWater({
      from: range.value[0].slice(0, 10),
      to: range.value[1].slice(0, 10)
    });
  } catch (e) {
    ElMessage.error((e as Error).message);
    costWater.value = null;
  } finally {
    costLoading.value = false;
  }
}

async function loadUnit() {
  unitLoading.value = true;
  try {
    unitData.value = await energyApi.getUnitConsumption({
      energy: 'water',
      granularity: 'day',
      from: range.value[0].slice(0, 10),
      to: range.value[1].slice(0, 10)
    });
  } catch (e) {
    ElMessage.error((e as Error).message);
    unitData.value = null;
  } finally {
    unitLoading.value = false;
  }
}

/**
 * 手动补采成本水（v1.8.8）：外部接口没有日期参数，重新拉取它当前提供的那一天。
 * 用于 11:30 定时拉取时接口尚未返回数据的情况；不改动定时任务。
 */
async function collectCostWater() {
  collecting.value = true;
  try {
    const res = await adminApi.collectCostWater();
    ElMessage.success(`已补采 ${res.date} 成本水 ${res.costWaterT.toFixed(3)} t`);
    if (costMode.value) await loadCostWater();
    else if (unitMode.value) await loadUnit();
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    collecting.value = false;
  }
}

function switchMode(v: 'usage' | 'cost' | 'unit') {
  mode.value = v;
  if (v === 'cost') {
    range.value = costMonthRange();
    void loadCostWater();
  } else if (v === 'unit') {
    range.value = costMonthRange();
    void loadUnit();
  } else {
    granularity.value = 'hour';
    range.value = [usageQuickStart(0), closedHourText()];
    void load();
  }
}

function onModeChange(v: string) {
  switchMode(v === 'cost' ? 'cost' : v === 'unit' ? 'unit' : 'usage');
}

/** 查询 / 日期变化：按当前模式打对应接口 */
function reload() {
  if (costMode.value) void loadCostWater();
  else if (unitMode.value) void loadUnit();
  else void load();
}

function applyQuick(hours: number, gran: 'hour' | 'day' | 'month') {
  // 先切粒度（触发默认区间），再用快捷区间覆盖，顺序不能反。
  granularity.value = gran;
  // 终点取「最后一个已结算整点」：小时用量要等整点过后才算得出（v1.4.4）
  range.value = [usageQuickStart(hours), closedHourText()];
  void load();
}

/** 汽页粒度切换：先套用该粒度的默认区间，再查询 */
function onGranularityChange(g: 'hour' | 'day' | 'month') {
  granularity.value = g;
  range.value = defaultRangeFor(g);
  void load();
}

/** 粒度切换：先套用该粒度的默认区间（日=当月、月=近12个月），再查询 */
/** 区间合计（t） */
const totalT = computed(() => {
  const t = data.value?.totals;
  if (!t) return null;
  return props.energy === 'water' ? t.waterT : t.steamT;
});

/**
 * 列宽一律 min-width：全用固定 width 时 el-table 不会把剩余空间分给任何列，
 * 右侧就空出一大片（B-520 的「字段头分布不均」）。
 */
const columns = computed<TableColumn<UsageRow>[]>(() => {
  const list: TableColumn<UsageRow>[] = [
    { prop: 'label', label: '时间', minWidth: 140, mono: true }
  ];
  if (showUsage.value) {
    list.push({ prop: 'usageText', label: `本时段用量（${meta.unit}）`, minWidth: 160, mono: true });
  }
  if (showOutput.value) {
    list.push({ prop: 'outputText', label: `产量（${outputUnit.value}）`, minWidth: 130, mono: true });
  }
  if (showUnit.value) {
    list.push({ prop: 'unitText', label: `单耗（${unitName.value || `${meta.unit}/标箱`}）`, minWidth: 160, mono: true });
  }
  list.push(
    { prop: 'deltaText', label: '较上一时段', minWidth: 130, mono: true },
    { prop: 'quality', label: '数据质量', minWidth: 130, slot: 'col-quality' }
  );
  return list;
});

function fetchHours(query: PageQuery): Promise<PageResult<UsageRow>> {
  const page = Math.max(1, query.page ?? 1);
  const size = Math.max(1, query.pageSize ?? 20);
  const start = (page - 1) * size;
  const kw = String(query.keyword ?? '').trim().toLowerCase();
  const filtered = kw ? rows.value.filter((r) => r.label.toLowerCase().includes(kw)) : rows.value;
  return Promise.resolve({
    list: filtered.slice(start, start + size),
    total: filtered.length,
    page,
    pageSize: size
  });
}
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" plain @click="notImplemented(`导出${isSteam ? '汽' : '水'}耗明细`)">
          <el-icon><Download /></el-icon>&nbsp;导出
        </el-button>
      </template>
    </PageHeader>

    <el-card shadow="never" class="mb-16">
      <div v-if="!isSteam" class="query__row" style="margin-bottom: 10px">
        <span class="query__label">查看</span>
        <el-radio-group :model-value="mode" size="small" @change="onModeChange">
          <el-radio-button value="usage">用量计量</el-radio-button>
          <el-radio-button value="cost">成本水利用率</el-radio-button>
          <el-radio-button value="unit">水单耗</el-radio-button>
        </el-radio-group>
        <span v-if="costMode" class="query__hint">
          成本水每天 11:30 拉取上一日 · 仅日粒度
        </span>
        <span v-else-if="unitMode" class="query__hint">
          水单耗 =（总用水量 − 成本水）× 1000 ÷ 标箱 · 仅日粒度
        </span>
        <el-button
          v-if="specialMode"
          size="small"
          :loading="collecting"
          title="外部接口无日期参数，重新拉取它当前提供的一天（通常为昨日）"
          @click="collectCostWater"
        >
          手动补采成本水
        </el-button>
      </div>
      <div class="query__row">
        <span class="query__label">起止时间</span>
        <el-date-picker
          v-model="range"
          type="datetimerange"
          value-format="YYYY-MM-DD HH:mm"
          format="YYYY-MM-DD HH:mm"
          range-separator="至"
          start-placeholder="开始时间"
          end-placeholder="结束时间"
          :clearable="false"
          style="width: 380px"
        />
        <template v-if="!specialMode">
          <template v-if="isSteam">
            <span class="query__label">粒度</span>
            <el-radio-group v-model="granularity" size="small" @change="onGranularityChange">
              <el-radio-button value="hour">小时</el-radio-button>
              <el-radio-button value="day">日</el-radio-button>
              <el-radio-button value="month">月</el-radio-button>
            </el-radio-group>
          </template>
          <!-- 三级联动：车间 → 用能类型 → 计量点（v1.5.2） -->
          <span class="query__label">车间</span>
          <el-select
            v-model="workshop"
            size="small"
            style="width: 140px"
            :loading="treeLoading"
            placeholder="选择车间"
            @change="load"
          >
            <el-option v-for="w in tree" :key="w.workshopCode" :label="w.workshop" :value="w.workshopCode" />
          </el-select>
          <span class="query__label">类型</span>
        <el-select
          v-model="usageType"
          size="small"
          style="width: 150px"
          clearable
          placeholder="全部类型"
          @change="load"
        >
          <el-option
            v-for="t in typeOptions"
            :key="t.usageType"
            :label="`${t.usageType}（${t.deviceCount || t.devices.length}）`"
            :value="t.usageType"
          />
        </el-select>
        <span class="query__label">设备</span>
        <el-select
          v-model="node"
          size="small"
          style="width: 250px"
          clearable
          :disabled="!usageType"
          :placeholder="usageType ? '全部设备 / 单表' : '请先选类型'"
          @change="load"
        >
          <el-option-group v-for="g in selectionGroups" :key="g.label" :label="g.label">
            <el-option v-for="n in g.items" :key="n.value" :label="n.label" :value="n.value" />
          </el-option-group>
        </el-select>
        <el-button-group>
          <el-button v-for="q in QUICK" :key="q.label" size="small" @click="applyQuick(q.hours, q.gran)">
            {{ q.label }}
          </el-button>
        </el-button-group>
        <template v-if="isSteam">
          <span class="query__label">显示</span>
          <el-checkbox v-model="showUsage" size="small" @change="load">用量</el-checkbox>
          <el-checkbox v-model="showOutput" size="small" @change="load">产量</el-checkbox>
          <el-checkbox v-model="showUnit" size="small" @change="load">单耗</el-checkbox>
        </template>
        </template>
        <el-button
          type="primary"
          size="small"
          :loading="costMode ? costLoading : unitMode ? unitLoading : loading"
          @click="reload"
        >查询</el-button>
      </div>
      <!-- 与电计量页统一：以下方一行展示当前口径与绑定入口 -->
      <div v-if="!specialMode" class="query__hint-row">
        <el-tag size="small" type="info" effect="plain">{{ selectionLabel }}</el-tag>
        <span class="query__hint">
          {{ selectedMeters.names.length ? `口径：${selectedMeters.names.slice(0, 4).join('、')}` : '车间总表口径' }}
          <template v-if="selectedMeters.names.length > 4"> 等 {{ selectedMeters.names.length }} 块表</template>
        </span>
        <el-button link type="primary" size="small" @click="router.push('/energy-config/meter-binding')">
          管理绑定
        </el-button>
      </div>
    </el-card>

    <div v-if="unitMode" v-loading="unitLoading" class="stat-grid">
      <StatCard
        label="期间水单耗"
        :value="fmtCost(unitData?.totalUnitKg)"
        unit="kg/箱"
        color="#722ed1"
        :loading="unitLoading"
        foot="（总用水量 − 成本水）× 1000 ÷ 标箱"
      />
      <StatCard
        label="工厂水用量"
        :value="fmtCost(unitNetTotal)"
        unit="t"
        color="#387bff"
        :loading="unitLoading"
        foot="总用水量 − 成本水（按生产日汇总）"
      />
      <StatCard
        label="成本水抵扣"
        :value="fmtCost(unitCostTotal)"
        unit="t"
        color="#bd7e00"
        :loading="unitLoading"
        foot="外部接口每日 11:30 采集"
      />
      <StatCard
        label="期间产量"
        :value="fmtCost(unitOutputTotal)"
        unit="标箱"
        color="#2a814b"
        :loading="unitLoading"
        foot="产量缺失或为 0 时单耗显示 --"
      />
    </div>

    <div v-else-if="costMode" v-loading="costLoading" class="stat-grid">
      <StatCard
        label="总用水量"
        :value="fmtCost(costLatest?.totalWaterT)"
        unit="t"
        color="#387bff"
        :loading="costLoading"
        :foot="costLatest ? `${costLatest.date} · 本系统水表自然日合计` : '暂无数据'"
      />
      <StatCard
        label="成本水用量"
        :value="fmtCost(costLatest?.costWaterT)"
        unit="t"
        color="#bd7e00"
        :loading="costLoading"
        :foot="costLatest?.costWaterPresent ? `${costLatest.date} · 外部接口` : '尚未采集（每天 11:30 拉取上一日）'"
      />
      <StatCard
        label="水利用率"
        :value="fmtCost(costLatest?.utilization)"
        unit="%"
        color="#722ed1"
        :loading="costLoading"
        :foot="`成本水 × ${costWater?.factor ?? 0.65} ÷ 总用水量 × 100%`"
      />
    </div>

    <div v-else class="stat-grid">
      <StatCard
        :label="`区间累计用${isSteam ? '汽' : '水'}`"
        :value="totalT === null || totalT === undefined ? '--' : totalT.toFixed(3)"
        unit="t"
        :color="meta.color"
        :loading="loading"
        :foot="totals ? `${totals.from} 至 ${totals.to} · ${totals.buckets} 个时段` : ''"
      />
      <StatCard
        :label="`区间折合用${isSteam ? '汽' : '水'}`"
        :value="totalT === null || totalT === undefined ? '--' : int(totalT)"
        unit="t"
        color="#86909c"
        :loading="loading"
        foot="只累加质量可信的小时差值"
      />
      <StatCard
        label="缺数时段"
        :value="data ? missingBuckets : '--'"
        unit="个"
        :color="missingBuckets > 0 ? '#bd7e00' : '#2a814b'"
        :loading="loading"
        foot="缺数显示 --，不补 0"
      />
      <template v-if="isSteam">
        <StatCard
          label="区间产量"
          :value="outputs.some((v) => v !== null) ? int(outputs.reduce<number>((a, v) => a + (v ?? 0), 0)) : '--'"
          :unit="outputUnit"
          color="#2a814b"
          :loading="loading"
          foot="汽按整个车间的产量计算"
        />
        <StatCard
          label="区间单耗"
          :value="unitValues.some((v) => v !== null) ? (unitValues.filter((v) => v !== null).pop() as number).toFixed(3) : '--'"
          :unit="unitName || `${meta.unit}/标箱`"
          color="#bd7e00"
          :loading="loading"
          foot="累计单耗 = 区间用量 ÷ 区间产量"
        />
        <StatCard
          label="模型基准汽耗强度"
          :value="energyModel.steamPerBottleKg"
          unit="kg/瓶"
          color="#1664ff"
          foot="实际强度需产量接入后才能算"
        />
      </template>
    </div>

    <el-alert v-if="!specialMode && emptyHint" type="info" :closable="false" show-icon class="mb-16" :title="emptyHint" />

    <el-alert
      v-if="costEmpty"
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="尚未采集成本水数据"
      description="外部接口每天 11:00 更新上一自然日数据，系统 11:30 拉取；可执行 python manage.py collect_cost_water 手动补采。"
    />

    <el-alert
      v-if="unitEmpty"
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="暂无可用水单耗"
      description="水单耗需要总用水量、成本水与标箱产量同时存在；成本水每天 11:30 采集上一日。"
    />

    <ChartPanel
      v-if="unitMode"
      title="水单耗趋势（kg/箱）"
      :option="unitOption"
      :height="320"
      class="mt-16"
    />

    <ChartPanel
      v-else-if="costMode"
      title="成本水日用量与水利用率"
      :option="costOption"
      :height="320"
      class="mt-16"
    />

    <ChartPanel
      v-else
      :title="`区间用${isSteam ? '汽' : '水'}趋势 · ${selectionLabel}`"
      :option="chartOption"
      :height="280"
      class="mt-16"
    />

    <el-card v-if="unitMode" shadow="never" class="mt-16">
      <template #header>
        <div class="card-head">
          <span>水单耗明细</span>
          <span class="card-head__note">
            水单耗 =（总用水量 − 成本水）× 1000 ÷ 标箱 · 缺数显示 <code>--</code>
          </span>
        </div>
      </template>
      <el-table v-loading="unitLoading" :data="unitRows" size="small" max-height="440" empty-text="暂无可用水单耗">
        <el-table-column prop="label" label="日期" min-width="120" />
        <el-table-column label="总用水量（t）" min-width="130" align="right">
          <template #default="{ row }">{{ fmtCost(row.usage) }}</template>
        </el-table-column>
        <el-table-column label="成本水（t）" min-width="120" align="right">
          <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
        </el-table-column>
        <el-table-column label="工厂水用量（t）" min-width="130" align="right">
          <template #default="{ row }">{{ fmtCost(row.net) }}</template>
        </el-table-column>
        <el-table-column label="产量（标箱）" min-width="130" align="right">
          <template #default="{ row }">{{ fmtCost(row.output) }}</template>
        </el-table-column>
        <el-table-column label="单耗（kg/箱）" min-width="140" align="right">
          <template #default="{ row }">{{ fmtCost(row.unit) }}</template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-card v-else-if="costMode" shadow="never" class="mt-16">
      <template #header>
        <div class="card-head">
          <span>成本水日明细</span>
          <span class="card-head__note">
            总用水量取本系统水表自然日合计 · 成本水取外部接口 · 缺数显示 <code>--</code>
          </span>
        </div>
      </template>
      <el-table v-loading="costLoading" :data="costRows" size="small" max-height="420" empty-text="暂无成本水数据">
        <el-table-column prop="date" label="日期" width="120" />
        <el-table-column label="总用水量（t）" min-width="130" align="right">
          <template #default="{ row }">{{ fmtCost(row.totalWaterT) }}</template>
        </el-table-column>
        <el-table-column label="成本水用量（t）" min-width="140" align="right">
          <template #default="{ row }">{{ fmtCost(row.costWaterT) }}</template>
        </el-table-column>
        <el-table-column label="水利用率（%）" min-width="140" align="right">
          <template #default="{ row }">{{ fmtCost(row.utilization) }}</template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="row.costWaterPresent ? 'success' : 'info'" size="small">
              {{ row.costWaterPresent ? '已采集' : '未采集' }}
            </el-tag>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <div v-else class="mt-16">
      <TablePage
        :columns="columns"
        :fetch="fetchHours"
        :extra-query="extraQuery"
        keyword-placeholder="按时间检索，如 09-24 08"
        :page-size="20"
        :max-height="420"
      >
        <template #col-quality="{ row }">
          <el-tag v-if="row.quality === 'ok'" type="success" size="small">完整</el-tag>
          <el-tag v-else-if="row.quality === 'partial'" type="warning" size="small">部分缺数</el-tag>
          <el-tag v-else-if="row.quality" type="info" size="small">缺数</el-tag>
          <span v-else>—</span>
        </template>
        <template #toolbar><span class="t-subtle">共 {{ rows.length }} 个时段（最新在上）</span></template>
      </TablePage>
    </div>
  </div>
</template>

<style scoped lang="scss">
.stat-grid { margin-bottom: 16px; }
.mt-16 { margin-top: 16px; }
.mb-16 { margin-bottom: 16px; }
.query__row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.query__label {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
.query__hint {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}
.query__hint-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  flex-wrap: wrap;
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
