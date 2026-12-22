<script setup lang="ts">
/**
 * RealtimeView —— 实时告警
 * 只展示「未处理」告警，支持单条与批量确认（v1.11.0）、告警清单 CSV 导出。
 * 确认只写 acked_by / acked_at；这次写操作会经 AdminAuthMiddleware 落入
 * 操作审计日志（/log/operation 可查，v1.13.4 起为真实数据）。
 */
import { computed, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { adminApi, clearApiCache, type AlarmRecord } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import TablePage from '@/components/TablePage.vue';
import type { TableColumn } from '@/components/table-types';
import AlarmLevelTag from '@/components/AlarmLevelTag.vue';

const level = ref('');
const tableRef = ref<InstanceType<typeof TablePage> | null>(null);
const selected = ref<AlarmRecord[]>([]);
const acking = ref(false);
const exporting = ref(false);

const extraQuery = computed(() => ({ status: 'active', ...(level.value ? { level: level.value } : {}) }));

const columns: TableColumn[] = [
  { prop: 'code', label: '告警编号', width: 180 },
  { prop: 'level', label: '级别', width: 80, slot: 'col-level' },
  { prop: 'source', label: '来源', width: 170 },
  { prop: 'content', label: '内容', minWidth: 240 },
  { prop: 'value', label: '触发值', width: 110, mono: true },
  { prop: 'threshold', label: '阈值', width: 110, mono: true },
  { prop: 'occurredAt', label: '发生时间', width: 180, mono: true }
];

async function ack(row: AlarmRecord) {
  try {
    await ElMessageBox.confirm(`确认已处理告警「${row.content}」？`, '确认告警', { type: 'warning' });
  } catch {
    return;
  }
  await adminApi.ackAlarm(row.id);
  // v1.13.0：清掉 GET 缓存（含 /api/admin/overview），数据中心下轮取数即时反映
  clearApiCache();
  ElMessage.success('已确认，该告警不再出现在未处理列表'); // 写操作已由后端中间件记入审计日志
}

/** 批量确认（v1.11.0）：勾选多条一次提交；后端幂等，已确认 / 已恢复的自动跳过 */
async function ackBatch() {
  if (!selected.value.length) {
    ElMessage.warning('请先勾选要确认的告警');
    return;
  }
  try {
    await ElMessageBox.confirm(`批量确认选中的 ${selected.value.length} 条告警？`, '批量确认', {
      type: 'warning'
    });
  } catch {
    return;
  }
  acking.value = true;
  try {
    const res = await adminApi.ackAlarmsBatch(selected.value.map((r) => r.id));
    clearApiCache();
    ElMessage.success(`已确认 ${res.acked} 条${res.missing ? `，${res.missing} 条已不存在` : ''}`);
    selected.value = [];
    tableRef.value?.reload();
  } catch (e) {
    ElMessage.error((e as Error).message || '批量确认失败');
  } finally {
    acking.value = false;
  }
}

/** 导出当前筛选下的告警清单 CSV（与列表同筛选，v1.11.0） */
async function exportCsv() {
  exporting.value = true;
  try {
    const token = localStorage.getItem('eep_token') ?? '';
    const qs = new URLSearchParams({ status: 'active' });
    if (level.value) qs.set('level', level.value);
    const res = await fetch(`/api/admin/export/alarms.csv?${qs}`, {
      headers: { Authorization: `Bearer ${token}` }
    });
    if (!res.ok) throw new Error(`导出失败：HTTP ${res.status}`);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `实时告警_${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
    ElMessage.success('已导出 CSV');
  } catch (e) {
    ElMessage.error((e as Error).message || '导出失败');
  } finally {
    exporting.value = false;
  }
}
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button
          type="primary"
          plain
          :disabled="!selected.length"
          :loading="acking"
          @click="ackBatch"
        >
          <el-icon><Select /></el-icon>&nbsp;批量确认{{ selected.length ? `（${selected.length}）` : '' }}
        </el-button>
        <el-button plain :loading="exporting" @click="exportCsv">
          <el-icon><Download /></el-icon>&nbsp;导出
        </el-button>
      </template>
    </PageHeader>

    <TablePage
      ref="tableRef"
      :columns="columns"
      :fetch="adminApi.getAlarms"
      :extra-query="extraQuery"
      keyword-placeholder="告警编号 / 来源 / 内容"
      :op-width="120"
      row-key="id"
      selectable
      @selection-change="(rows: AlarmRecord[]) => (selected = rows)"
    >
      <template #filters>
        <el-select v-model="level" placeholder="全部级别" clearable style="width: 140px">
          <el-option label="严重" value="critical" />
          <el-option label="重要" value="major" />
          <el-option label="次要" value="minor" />
          <el-option label="提示" value="info" />
        </el-select>
      </template>

      <template #col-level="{ row }">
        <AlarmLevelTag :level="row.level" />
      </template>

      <template #op="{ row }">
        <el-button link type="primary" @click="ack(row)">确认</el-button>
      </template>
    </TablePage>
  </div>
</template>
