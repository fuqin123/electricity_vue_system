<script setup lang="ts">
/**
 * StandardUnitView —— 能源配置管理 · 标准单耗配置
 *
 * 一行 = 产线 × 瓶型容量，电/水/汽三列。
 * `value = null` 或 0 在界面显示 `-`：0 不能画成一条贴在零轴上的目标线。
 *
 * 水 / 汽目前只有车间总表、没有分线实测；这里仍允许配置（为后续分线计量留位置），
 * 页面会明确标注，不把配置值伪装成可计算的分线实际值。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import {
  adminApi,
  energyApi,
  type StandardUnitLineOption,
  type StandardUnitOptions,
  type StandardUnitRow,
  type WorkshopStandardItem
} from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';

const options = ref<StandardUnitOptions>({ workshops: [], lines: [], energies: [], rows: [] });
const rows = ref<StandardUnitRow[]>([]);
const loading = ref(false);
const saving = ref(false);

const filters = reactive({ workshop: '', line: '', capacity: '' });

/* ── 标准单耗配置（v1.13.5 车间口径；v1.14.0 分项 + 计量绑定树任意口径）──
 * 三组：① workshop 车间整体（电/水/汽）；② ice_water / air / aux_all 辅机分项
 * 预设（电，日报辅机分项对比列读这里）；③ 其他口径（电）：从「计量绑定树」选
 * 车间 / 类型 / 设备添加（如给调配用电配标准），电计量页虚线按所选口径
 * 自动匹配（设备行 > 类型行 > 预设分项 > 车间整体）。瓶胚只计电量，预设无行。 */
const wsItems = ref<WorkshopStandardItem[]>([]);
const wsValues = reactive<Record<string, Record<string, string>>>({});
const wsSaving = ref(false);

const wsGroups = computed(() => [
  {
    key: 'workshop',
    title: '车间整体',
    hint: '大屏「车间目标」与计量页车间口径的标准虚线读这里',
    items: wsItems.value.filter((it) => it.scope === 'workshop')
  },
  {
    key: 'aux',
    title: '辅机分项（只配电）',
    hint: '能源日报辅机分项的标准对比列读这里；瓶胚只计电量，不配标准',
    items: wsItems.value.filter((it) => ['ice_water', 'air', 'aux_all'].includes(it.scope))
  }
]);

const BINDING_SCOPE_RE = /^b[wdt]:\d+$/;

/** 其他口径行（计量绑定树的车间 / 类型 / 设备，电） */
interface BindingRow {
  scope: string;
  label: string;
  value: string;
  /** true = 本次新添加、还没保存过 —— 删除时不用发 deletes */
  isNew: boolean;
}
const bindingRows = ref<BindingRow[]>([]);
/** 本轮保存要整行删除的口径 */
const pendingDeletes = ref<string[]>([]);
/** 「添加」的级联选择值（任意层可选中） */
const newScope = ref<string[]>([]);
const newScopeValue = ref('');

/** 级联选项：绑定树车间(BWS-x) → 类型 → 设备，任意层可选 */
const scopeOptions = ref<{ value: string; label: string; children?: { value: string; label: string; children?: { value: string; label: string }[] }[] }[]>([]);

function fillWsValues(items: WorkshopStandardItem[]) {
  wsItems.value = items;
  wsValuesClear();
  for (const it of items) {
    wsValues[it.scope] = wsValues[it.scope] ?? {};
    wsValues[it.scope][it.energy] = it.value === null ? '' : String(it.value);
  }
  bindingRows.value = items
    .filter((it) => BINDING_SCOPE_RE.test(it.scope))
    .map((it) => ({ scope: it.scope, label: it.label, value: it.value === null ? '' : String(it.value), isNew: false }));
  pendingDeletes.value = [];
  newScope.value = [];
  newScopeValue.value = '';
}

function wsValuesClear() {
  for (const k of Object.keys(wsValues)) delete wsValues[k];
}

/** el-input 的 v-model 不能写可选链（编译后不是合法赋值目标），给一对显式读写 */
function wsValue(scope: string, energy: string): string {
  return wsValues[scope]?.[energy] ?? '';
}

function setWsValue(scope: string, energy: string, v: string) {
  wsValues[scope] = wsValues[scope] ?? {};
  wsValues[scope][energy] = v;
}

function wsBindingValue(row: BindingRow): string {
  return row.value;
}

function setWsBindingValue(row: BindingRow, v: string) {
  row.value = v;
}

function removeBindingRow(row: BindingRow) {
  bindingRows.value = bindingRows.value.filter((r) => r.scope !== row.scope);
  if (!row.isNew) pendingDeletes.value.push(row.scope);
}

/** 从级联选项里找口径的显示名 */
function scopeLabel(scope: string): string {
  const walk = (nodes: { value: string; label: string; children?: unknown[] }[]): string | null => {
    for (const n of nodes) {
      if (n.value === scope) return n.label;
      if (n.children) {
        const hit = walk(n.children as { value: string; label: string; children?: unknown[] }[]);
        if (hit) return hit;
      }
    }
    return null;
  };
  return walk(scopeOptions.value) ?? scope;
}

function addBindingRow() {
  const parts = newScope.value ?? [];
  const scope = String(parts[parts.length - 1] ?? '');
  if (!BINDING_SCOPE_RE.test(scope)) {
    ElMessage.warning('请先选择车间 / 类型 / 设备');
    return;
  }
  if (bindingRows.value.some((r) => r.scope === scope)) {
    ElMessage.warning('该口径已有标准行');
    return;
  }
  bindingRows.value.push({ scope, label: scopeLabel(scope), value: newScopeValue.value.trim(), isNew: true });
  newScope.value = [];
  newScopeValue.value = '';
}

function loadWorkshopStandards() {
  adminApi
    .getWorkshopStandardUnits()
    .then((data) => fillWsValues(data.items))
    .catch((e: Error) => ElMessage.error(e.message));
}

async function saveWorkshop() {
  const values: Record<string, Record<string, string | null>> = {};
  for (const it of wsItems.value) {
    const raw = (wsValues[it.scope]?.[it.energy] ?? '').trim();
    values[it.scope] = values[it.scope] ?? {};
    if (raw === '') {
      values[it.scope][it.energy] = null;
      continue;
    }
    const num = Number(raw);
    if (!Number.isFinite(num) || num < 0) {
      ElMessage.warning(`「${it.label}」标准单耗必须是非负数字或留空`);
      return;
    }
    values[it.scope][it.energy] = raw;
  }
  for (const row of bindingRows.value) {
    const raw = row.value.trim();
    if (raw !== '') {
      const num = Number(raw);
      if (!Number.isFinite(num) || num < 0) {
        ElMessage.warning(`「${row.label}」标准单耗必须是非负数字或留空`);
        return;
      }
    }
    values[row.scope] = { ELECTRIC: raw === '' ? null : raw };
  }
  wsSaving.value = true;
  try {
    const data = await adminApi.saveWorkshopStandardUnits(values, pendingDeletes.value);
    fillWsValues(data.items);
    ElMessage.success('标准单耗已保存，图表 / 目标线 / 日报标准列即时生效');
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    wsSaving.value = false;
  }
}

function loadScopeTree() {
  energyApi
    .getMeterCategories({ kind: 'elec' })
    .then((res) => {
      scopeOptions.value = res.tree
        .filter((w) => w.bindingDriven)
        .map((w) => ({
          value: w.workshopCode.replace(/^BWS-/, 'bw:'),
          label: w.workshop,
          children: w.types
            .filter((t) => t.id != null && (t.bindings?.length ?? 0) > 0)
            .map((t) => ({
              value: `bt:${t.id}`,
              label: t.usageType,
              children: (t.bindings ?? []).map((b) => ({
                value: `bd:${b.id}`,
                label: b.deviceName || b.name
              }))
            }))
        }))
        .filter((w) => (w.children?.length ?? 0) > 0);
    })
    .catch(() => {
      scopeOptions.value = []; // 树取不到只是不能添加行，不影响既有配置的展示与保存
    });
}

const lineOptions = computed(() =>
  filters.workshop
    ? options.value.lines.filter((l) => l.workshopCode === filters.workshop)
    : options.value.lines
);

function onWorkshopChange() {
  filters.line = '';
}

function load() {
  loading.value = true;
  adminApi
    .getStandardUnits({
      workshop: filters.workshop || undefined,
      line: filters.line || undefined,
      capacity: filters.capacity.trim() || undefined
    })
    .then((data) => {
      options.value = data;
      rows.value = data.rows;
    })
    .catch((e: Error) => ElMessage.error(e.message))
    .finally(() => {
      loading.value = false;
    });
}

function resetFilters() {
  filters.workshop = '';
  filters.line = '';
  filters.capacity = '';
  load();
}

/** 0 与 null 都显示 -；其余按最多 4 位小数显示，避免 8.5000 这种噪声 */
function formatStd(value: number | null | undefined): string {
  if (value === null || value === undefined || Number(value) === 0) return '-';
  return Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 3, maximumFractionDigits: 3 });
}

/* ── 新增 / 修改 ───────────────────────────────────────── */
const dialog = reactive({
  visible: false,
  adding: true,
  line: '',
  bottleCapacity: '',
  values: { ELECTRIC: '', WATER: '', STEAM: '' } as Record<string, string>,
  remark: ''
});

const dialogLine = computed<StandardUnitLineOption | undefined>(() =>
  options.value.lines.find((l) => l.code === dialog.line)
);

function onDialogLineChange() {
  if (dialog.adding) dialog.bottleCapacity = dialogLine.value?.capacity ?? '';
}

function openAdd() {
  dialog.adding = true;
  dialog.line = lineOptions.value[0]?.code ?? options.value.lines[0]?.code ?? '';
  dialog.bottleCapacity = dialogLine.value?.capacity ?? '';
  dialog.values = { ELECTRIC: '', WATER: '', STEAM: '' };
  dialog.remark = '';
  dialog.visible = true;
}

function openEdit(row: StandardUnitRow) {
  dialog.adding = false;
  dialog.line = row.line;
  dialog.bottleCapacity = row.bottleCapacity;
  dialog.values = {
    ELECTRIC: row.values.ELECTRIC === null ? '' : String(row.values.ELECTRIC),
    WATER: row.values.WATER === null ? '' : String(row.values.WATER),
    STEAM: row.values.STEAM === null ? '' : String(row.values.STEAM)
  };
  dialog.remark = row.remark;
  dialog.visible = true;
}

async function save() {
  if (!dialog.line) {
    ElMessage.warning('请选择产线');
    return;
  }
  if (!dialog.bottleCapacity.trim()) {
    ElMessage.warning('请填写瓶型容量，如 500ml');
    return;
  }
  const values: Record<string, string | null> = {};
  for (const code of ['ELECTRIC', 'WATER', 'STEAM']) {
    const raw = (dialog.values[code] ?? '').trim();
    if (raw === '') {
      values[code] = null;
      continue;
    }
    const num = Number(raw);
    if (!Number.isFinite(num) || num < 0) {
      ElMessage.warning(`标准单耗必须是非负数字或留空（${code}）`);
      return;
    }
    values[code] = raw;
  }
  saving.value = true;
  try {
    await adminApi.saveStandardUnit({
      line: dialog.line,
      bottleCapacity: dialog.bottleCapacity.trim(),
      values,
      remark: dialog.remark
    });
    ElMessage.success(dialog.adding ? '已新增标准单耗' : '已保存修改');
    dialog.visible = false;
    load();
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    saving.value = false;
  }
}

async function remove(row: StandardUnitRow) {
  try {
    await ElMessageBox.confirm(
      `确定删除「${row.workshop || '—'} · ${row.lineName} · ${row.bottleCapacity || '未填瓶型'}」的标准单耗吗？`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    );
  } catch {
    return;
  }
  try {
    await adminApi.deleteStandardUnit(row.line, row.bottleCapacity);
    ElMessage.success('已删除');
    load();
  } catch (e) {
    ElMessage.error((e as Error).message);
  }
}

onMounted(() => {
  load();
  loadWorkshopStandards();
  loadScopeTree();
});
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" @click="openAdd">新增</el-button>
      </template>
    </PageHeader>

    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="标准单耗配置"
      description="一行对应「产线 + 瓶型容量」，单位为标箱口径（电 kWh/标箱，水/汽 kg/标箱），与大屏 / 日报显示一致，按实际数值填写即可。单耗为 0 或未配置时显示 -，不会画成 0 目标线。水/汽目前只有车间总表，分线标准仅作为后续分线计量配置，不代表已有分线实测。"
    />

    <el-card shadow="never" class="mb-16">
      <template #header>
        <div class="ws-head">
          <span>车间 / 辅机标准单耗</span>
          <span class="ws-hint">车间口径没有瓶型维度；辅机分项（冰水 / 高低压 / 整体）供能源日报对比；瓶胚只计电量，不配标准</span>
        </div>
      </template>
      <div v-for="g in wsGroups" :key="g.key" class="ws-group">
        <div class="ws-group__title">
          <span>{{ g.title }}</span>
          <span class="ws-hint">{{ g.hint }}</span>
        </div>
        <div class="ws-row">
          <div v-for="it in g.items" :key="`${it.scope}-${it.energy}`" class="ws-item">
            <span class="ws-label">{{ it.label }}标准单耗（{{ it.unit }}）</span>
            <el-input
              :model-value="wsValue(it.scope, it.energy)"
              :placeholder="it.value === null ? '未标定' : String(it.value)"
              clearable
              style="width: 160px"
              @update:model-value="(v: string) => setWsValue(it.scope, it.energy, v)"
            />
          </div>
        </div>
      </div>

      <div class="ws-group">
        <div class="ws-group__title">
          <span>其他口径（计量绑定树）</span>
          <span class="ws-hint">按车间 / 类型 / 设备添加标准（如调配用电）；电计量页虚线按所选口径自动匹配：设备行 &gt; 类型行 &gt; 预设分项 &gt; 车间整体</span>
        </div>
        <el-table
          v-if="bindingRows.length"
          :data="bindingRows"
          size="small"
          border
          class="ws-table"
        >
          <el-table-column prop="label" label="口径" min-width="240" />
          <el-table-column label="标准单耗（kWh/标箱）" width="220" align="right">
            <template #default="{ row }">
              <el-input
                :model-value="wsBindingValue(row)"
                :placeholder="
                  (wsItems.find((it) => it.scope === row.scope)?.value ?? null) === null
                    ? '未标定'
                    : String(wsItems.find((it) => it.scope === row.scope)?.value)
                "
                clearable
                @update:model-value="(v: string) => setWsBindingValue(row, v)"
              />
            </template>
          </el-table-column>
          <el-table-column label="操作" width="90" align="center">
            <template #default="{ row }">
              <el-button link type="danger" @click="removeBindingRow(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div class="ws-row">
          <el-cascader
            v-model="newScope"
            :options="scopeOptions"
            placeholder="选择车间 / 类型 / 设备（任意层级）"
            style="width: 320px"
            clearable
          />
          <el-input
            v-model="newScopeValue"
            placeholder="标准单耗，如 0.2"
            style="width: 160px"
          >
            <template #append>kWh/标箱</template>
          </el-input>
          <el-button @click="addBindingRow">添加</el-button>
        </div>
      </div>
      <div class="ws-actions">
        <el-button type="primary" :loading="wsSaving" @click="saveWorkshop">保存标准</el-button>
      </div>
    </el-card>

    <el-card shadow="never">
      <div class="filters">
        <span class="label">车间</span>
        <el-select
          v-model="filters.workshop"
          clearable
          placeholder="全部车间"
          style="width: 180px"
          @change="onWorkshopChange"
        >
          <el-option v-for="w in options.workshops" :key="w.code" :label="w.name" :value="w.code" />
        </el-select>

        <span class="label">产线</span>
        <el-select v-model="filters.line" clearable placeholder="全部产线" style="width: 200px">
          <el-option
            v-for="l in lineOptions"
            :key="l.code"
            :label="`${l.code} ${l.name}`"
            :value="l.code"
          />
        </el-select>

        <span class="label">瓶型容量</span>
        <el-input
          v-model="filters.capacity"
          clearable
          placeholder="如 500ml"
          style="width: 150px"
          @keyup.enter="load"
        />

        <el-button type="primary" :loading="loading" @click="load">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>

      <el-table v-loading="loading" :data="rows" border stripe empty-text="暂无标准单耗配置，点击右上角「新增」">
        <el-table-column label="序号" width="70" align="center">
          <template #default="{ $index }">{{ $index + 1 }}</template>
        </el-table-column>
        <el-table-column prop="workshop" label="车间名" min-width="130" />
        <el-table-column prop="line" label="产线编码" min-width="110" />
        <el-table-column prop="lineName" label="产线名称" min-width="120" />
        <el-table-column prop="bottleCapacity" label="瓶型容量" min-width="110">
          <template #default="{ row }">{{ row.bottleCapacity || '-' }}</template>
        </el-table-column>
        <el-table-column label="电标准单耗" min-width="120" align="right">
          <template #default="{ row }">{{ formatStd(row.values.ELECTRIC) }}</template>
        </el-table-column>
        <el-table-column label="水标准单耗" min-width="120" align="right">
          <template #default="{ row }">{{ formatStd(row.values.WATER) }}</template>
        </el-table-column>
        <el-table-column label="汽标准单耗" min-width="120" align="right">
          <template #default="{ row }">{{ formatStd(row.values.STEAM) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit(row)">修改</el-button>
            <el-button link type="danger" @click="remove(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <el-dialog
      v-model="dialog.visible"
      :title="dialog.adding ? '新增标准单耗' : '修改标准单耗'"
      width="560px"
    >
      <el-form label-width="100px">
        <el-form-item label="产线">
          <el-select
            v-model="dialog.line"
            filterable
            :disabled="!dialog.adding"
            placeholder="选择产线"
            style="width: 100%"
            @change="onDialogLineChange"
          >
            <el-option
              v-for="l in options.lines"
              :key="l.code"
              :label="`${l.workshop ? l.workshop + ' · ' : ''}${l.code} ${l.name}`"
              :value="l.code"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="瓶型容量" required>
          <el-input
            v-model="dialog.bottleCapacity"
            :disabled="!dialog.adding"
            placeholder="如 500ml / 550ml / 1L"
          />
        </el-form-item>
        <el-form-item label="电标准单耗">
          <el-input v-model="dialog.values.ELECTRIC" placeholder="留空 = 未配置" clearable>
            <template #append>kWh/标箱</template>
          </el-input>
        </el-form-item>
        <el-form-item label="水标准单耗">
          <el-input v-model="dialog.values.WATER" placeholder="留空 = 未配置" clearable>
            <template #append>kg/标箱</template>
          </el-input>
        </el-form-item>
        <el-form-item label="汽标准单耗">
          <el-input v-model="dialog.values.STEAM" placeholder="留空 = 未配置" clearable>
            <template #append>kg/标箱</template>
          </el-input>
        </el-form-item>
        <el-form-item label="说明">
          <el-input v-model="dialog.remark" maxlength="200" show-word-limit placeholder="可选" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog.visible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.mb-16 {
  margin-bottom: 16px;
}
.mb-12 {
  margin-bottom: 12px;
}
.mt-16 {
  margin-top: 16px;
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.card-head__note {
  margin-left: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.ws-head { display: flex; align-items: baseline; gap: 12px; }
.ws-hint { font-size: 12px; color: var(--el-text-color-secondary); }
.ws-group { margin-bottom: 4px; }
.ws-table { margin-bottom: 12px; }
.ws-group__title {
  display: flex;
  align-items: baseline;
  gap: 12px;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  margin-bottom: 10px;
}
.ws-row { display: flex; align-items: center; gap: 24px; flex-wrap: wrap; }
.ws-item { display: flex; align-items: center; gap: 8px; }
.ws-label { font-size: 13px; color: var(--el-text-color-regular); }
.ws-actions { margin-top: 12px; }
.filters {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
.label {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
</style>
