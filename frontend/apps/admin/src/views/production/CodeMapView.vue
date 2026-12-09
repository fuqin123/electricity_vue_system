<script setup lang="ts">
/**
 * CodeMapView —— 生产编码映射（v1.9.1）
 *
 * PLC 读取的品相 / 容量 / 入数都是无符号整数，在这里维护编码对照表。
 * 容量行的「标准入数」是标箱换算分母：标箱 = 箱数 × 实际入数 ÷ 标准入数。
 */
import { onMounted, reactive, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import {
  adminApi,
  type CapacityCodeRow,
  type InCountCodeRow,
  type ProductCodesResult,
  type VarietyCodeRow
} from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';

type Kind = 'variety' | 'capacity' | 'inCount';
const kind = ref<Kind>('variety');
const loading = ref(false);
const saving = ref(false);
const data = ref<ProductCodesResult>({ varieties: [], capacities: [], inCounts: [] });

const dialog = reactive({
  visible: false,
  editingId: null as number | null,
  code: 0,
  name: '',
  capacityMl: 300,
  standardInCount: null as number | null,
  inCount: 24,
  sort: 0
});

async function load() {
  loading.value = true;
  try {
    data.value = await adminApi.getProductCodes();
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    loading.value = false;
  }
}

function openAdd() {
  Object.assign(dialog, {
    visible: true,
    editingId: null,
    code: 0,
    name: '',
    capacityMl: 300,
    standardInCount: null,
    inCount: 24,
    sort: 0
  });
}

function openEdit(row: VarietyCodeRow | CapacityCodeRow | InCountCodeRow) {
  const anyRow = row as unknown as Record<string, unknown>;
  Object.assign(dialog, {
    visible: true,
    editingId: row.id,
    code: row.code,
    name: String(anyRow.name ?? ''),
    capacityMl: Number(anyRow.capacityMl ?? 300),
    standardInCount: (anyRow.standardInCount as number | null | undefined) ?? null,
    inCount: Number(anyRow.inCount ?? 24),
    sort: row.sort
  });
}

async function save() {
  saving.value = true;
  try {
    const base = { code: dialog.code, sort: dialog.sort };
    if (kind.value === 'variety') {
      const payload = { ...base, name: dialog.name.trim() };
      if (!payload.name) {
        ElMessage.warning('请填写品相名称');
        return;
      }
      if (dialog.editingId) await adminApi.updateProductCode('variety', dialog.editingId, payload);
      else await adminApi.createProductCode('variety', payload);
    } else if (kind.value === 'capacity') {
      const payload = {
        ...base,
        capacityMl: dialog.capacityMl,
        standardInCount: dialog.standardInCount
      };
      if (dialog.editingId) await adminApi.updateProductCode('capacity', dialog.editingId, payload);
      else await adminApi.createProductCode('capacity', payload);
    } else {
      const payload = { ...base, inCount: dialog.inCount };
      if (dialog.editingId) await adminApi.updateProductCode('inCount', dialog.editingId, payload);
      else await adminApi.createProductCode('inCount', payload);
    }
    ElMessage.success('编码映射已保存');
    dialog.visible = false;
    await load();
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    saving.value = false;
  }
}

async function remove(row: VarietyCodeRow | CapacityCodeRow | InCountCodeRow) {
  try {
    await ElMessageBox.confirm(`删除编码 ${row.code}？`, '删除确认', { type: 'warning' });
  } catch {
    return;
  }
  try {
    await adminApi.deleteProductCode(kind.value, row.id);
    ElMessage.success('已删除');
    await load();
  } catch (e) {
    ElMessage.error((e as Error).message);
  }
}

onMounted(load);
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" @click="openAdd">
          <el-icon><Plus /></el-icon>&nbsp;新增编码
        </el-button>
      </template>
    </PageHeader>

    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="标箱换算口径"
      description="标箱数 = PLC 箱数 × 实际入数 ÷ 容量对应的标准入数（四舍五入）。容量的「标准入数」留空时，该容量暂不计算标箱。"
    />

    <el-card v-loading="loading" shadow="never">
      <el-tabs v-model="kind">
        <el-tab-pane label="品相" name="variety">
          <el-table :data="data.varieties" border stripe empty-text="暂无品相编码">
            <el-table-column prop="code" label="编码" width="100" align="right" />
            <el-table-column prop="name" label="品相名称" min-width="180" />
            <el-table-column prop="sort" label="排序" width="90" align="right" />
            <el-table-column label="状态" width="90">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'info'" size="small">
                  {{ row.enabled ? '启用' : '停用' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="openEdit(row)">修改</el-button>
                <el-button link type="danger" @click="remove(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <el-tab-pane label="容量" name="capacity">
          <el-table :data="data.capacities" border stripe empty-text="暂无容量编码">
            <el-table-column prop="code" label="编码" width="100" align="right" />
            <el-table-column prop="capacityMl" label="容量（ml）" width="130" align="right" />
            <el-table-column label="标准入数" width="130" align="right">
              <template #default="{ row }">{{ row.standardInCount ?? '未配置' }}</template>
            </el-table-column>
            <el-table-column prop="sort" label="排序" width="90" align="right" />
            <el-table-column label="状态" width="90">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'info'" size="small">
                  {{ row.enabled ? '启用' : '停用' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="openEdit(row)">修改</el-button>
                <el-button link type="danger" @click="remove(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <el-tab-pane label="入数" name="inCount">
          <el-table :data="data.inCounts" border stripe empty-text="暂无入数编码">
            <el-table-column prop="code" label="编码" width="100" align="right" />
            <el-table-column prop="inCount" label="入数（瓶/箱）" width="150" align="right" />
            <el-table-column prop="sort" label="排序" width="90" align="right" />
            <el-table-column label="状态" width="90">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'info'" size="small">
                  {{ row.enabled ? '启用' : '停用' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="openEdit(row)">修改</el-button>
                <el-button link type="danger" @click="remove(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-dialog
      v-model="dialog.visible"
      :title="dialog.editingId ? '修改编码' : '新增编码'"
      width="460px"
    >
      <el-form label-width="110px">
        <el-form-item label="编码" required>
          <el-input-number v-model="dialog.code" :min="0" :max="99" controls-position="right" />
        </el-form-item>
        <template v-if="kind === 'variety'">
          <el-form-item label="品相名称" required>
            <el-input v-model="dialog.name" maxlength="64" placeholder="如 百事、七喜" />
          </el-form-item>
        </template>
        <template v-else-if="kind === 'capacity'">
          <el-form-item label="容量（ml）" required>
            <el-input-number v-model="dialog.capacityMl" :min="1" :max="100000" controls-position="right" />
          </el-form-item>
          <el-form-item label="标准入数">
            <el-input-number
              v-model="dialog.standardInCount"
              :min="1"
              :max="999"
              controls-position="right"
              placeholder="留空表示暂不计算"
            />
          </el-form-item>
        </template>
        <template v-else>
          <el-form-item label="入数（瓶/箱）" required>
            <el-input-number v-model="dialog.inCount" :min="1" :max="999" controls-position="right" />
          </el-form-item>
        </template>
        <el-form-item label="排序">
          <el-input-number v-model="dialog.sort" :min="0" :max="999" controls-position="right" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog.visible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.mb-16 { margin-bottom: 16px; }
</style>
