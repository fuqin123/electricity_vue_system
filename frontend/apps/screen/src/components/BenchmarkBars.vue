<script setup lang="ts">
/**
 * BenchmarkBars —— 单位电耗对标
 *
 * 条长 = 目标值 / 该对象实际值（达成度），越长越接近目标。
 * 由于六线单位电耗都落在 7—11 之间，用绝对值做条长会让所有条几乎等长、
 * 失去区分度，因此改用以目标为基准的达成度表达。
 */
import { computed } from 'vue';
import { thresholds, type LineData, type WorkshopData } from '@eep/shared';

const props = defineProps<{
  ws: WorkshopData;
  line: LineData;
}>();

interface BenchRow {
  key: string;
  value: number | null;
  cls: string;
  note: string;
}

const target = computed(() => props.line.standardUnitKwh ?? props.ws.targetUnitKwh);

const rows = computed<BenchRow[]>(() => {
  const valid = props.ws.lines.filter((l) => l.today.unitKwh !== null);
  const avg = valid.length
    ? valid.reduce((a, l) => a + (l.today.unitKwh as number), 0) / valid.length
    : 0;
  let best: LineData | null = null;
  valid.forEach((l) => {
    if (!best || (l.today.unitKwh as number) < (best.today.unitKwh as number)) best = l;
  });

  return [
    { key: `本线 ${props.line.name || props.line.id}`, value: props.line.today.unitKwh, cls: '', note: '实际' },
    { key: '车间平均', value: avg || null, cls: '', note: '六线均值' },
    { key: `最优线 ${best ? ((best as LineData).name || (best as LineData).id) : '--'}`, value: best ? (best as LineData).today.unitKwh : null, cls: 'is-ref', note: '标杆' },
    { key: '标准值', value: target.value, cls: 'is-target', note: '按线标准' }
  ];
});

/**
 * v1.14.0 口径修正：实际值（接口 unitKwh，kWh/千标箱）÷1000 换成 kWh/箱；
 * 标准值现场按 kWh/标箱 配置，**原值**使用，不再 ÷1000 —— 此前标准值被
 * ÷1000 显示成 0.000，达成度条与数值全部失真（现场反馈同「标准单耗 0.000」）。
 */
function actualPerCase(v: number | null): number | null {
  return v === null ? null : v / 1000;
}

function width(v: number | null) {
  const t = target.value;
  const a = actualPerCase(v);
  return t !== null && a && a > 0 ? Math.min((t / a) * 100, 100).toFixed(3) : '0.000';
}

/** 数值列显示：实际行换算 kWh/箱，标准行（is-target）原值已是 kWh/箱 */
function display(r: BenchRow): string {
  const v = r.value;
  if (v === null) return '--';
  return r.cls === 'is-target' ? v.toFixed(3) : actualPerCase(v)!.toFixed(3);
}

function color(r: BenchRow) {
  if (r.value === null) return '#6e78b4';
  if (r.cls === 'is-target') return '#ffb020';
  if (r.cls === 'is-ref') return '#35ed7e';
  return r.value > thresholds.unitKwhHigh ? '#ec48bd' : '#e8ecff';
}
</script>

<template>
  <div class="bench">
    <div v-for="r in rows" :key="r.key" class="bench__row" :class="r.cls">
      <span>{{ r.key }}</span>
      <div class="bench__bar"><i :style="{ width: width(r.value) + '%' }" /></div>
      <b :style="{ color: color(r) }">{{ display(r) }}</b>
    </div>
  </div>
</template>
