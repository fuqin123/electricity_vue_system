<script setup lang="ts">
/**
 * UserView —— 通知联系人 / 产线负责人（v1.9.0）
 *
 * ⚠ 这不是登录账号：现场登录仍走统一身份认证（SSO）。
 *   本页维护「谁负责哪条产线」以及飞书 open_id，用于异常通知时 @ 对应负责人。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { adminApi, type EnergyUserRow, type EnergyUserPayload, type LineMaster } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import TablePage from '@/components/TablePage.vue';
import type { TableColumn } from '@/components/table-types';

const status = ref('');
const tick = ref(0);
const extraQuery = computed(() => ({
  ...(status.value ? { status: status.value } : {}),
  tick: tick.value
}));

const lines = ref<LineMaster[]>([]);
const dialogVisible = ref(false);
const saving = ref(false);
const editing = ref<EnergyUserRow | null>(null);
const form = reactive<EnergyUserPayload>({
  username: '',
  nickname: '',
  feishuOpenId: '',
  lineCodes: [],
  roleName: '产线操作员',
  phone: '',
  email: '',
  status: 'enabled'
});

const columns: TableColumn[] = [
  { prop: 'username', label: '用户名', width: 130 },
  { prop: 'nickname', label: '姓名', width: 110 },
  { prop: 'lineName', label: '绑定产线', minWidth: 140 },
  { prop: 'feishuOpenId', label: '飞书 open_id', minWidth: 220 },
  { prop: 'roleName', label: '角色', width: 120, slot: 'col-role' },
  { prop: 'phone', label: '手机号', width: 140, mono: true },
  { prop: 'email', label: '邮箱', minWidth: 180 },
  { prop: 'status', label: '状态', width: 90, slot: 'col-status' }
];

async function loadLines() {
  try {
    const res = await adminApi.getLines({ page: 1, pageSize: 200 });
    lines.value = res.list.filter((l) => !l.nodeType || l.nodeType === 'line');
  } catch (e) {
    ElMessage.error((e as Error).message);
  }
}

function resetForm() {
  Object.assign(form, {
    username: '',
    nickname: '',
    feishuOpenId: '',
    lineCodes: [],
    roleName: '产线操作员',
    phone: '',
    email: '',
    status: 'enabled'
  });
}

function openCreate() {
  editing.value = null;
  resetForm();
  dialogVisible.value = true;
}

function openEdit(row: EnergyUserRow) {
  editing.value = row;
  Object.assign(form, {
    username: row.username,
    nickname: row.nickname,
    feishuOpenId: row.feishuOpenId,
    lineCodes: [...row.lineCodes],
    roleName: row.roleName,
    phone: row.phone,
    email: row.email,
    status: row.status
  });
  dialogVisible.value = true;
}

async function save() {
  if (!form.username.trim()) {
    ElMessage.warning('请填写用户名');
    return;
  }
  saving.value = true;
  try {
    if (editing.value) {
      await adminApi.updateEnergyUser(editing.value.id, { ...form });
      ElMessage.success('联系人已更新');
    } else {
      await adminApi.createEnergyUser({ ...form });
      ElMessage.success('联系人已新增');
    }
    dialogVisible.value = false;
    tick.value += 1;
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    saving.value = false;
  }
}

async function remove(row: EnergyUserRow) {
  try {
    await ElMessageBox.confirm(`确定删除联系人「${row.nickname || row.username}」？`, '删除确认', {
      type: 'warning'
    });
  } catch {
    return;
  }
  try {
    await adminApi.deleteEnergyUser(row.id);
    ElMessage.success('已删除');
    tick.value += 1;
  } catch (e) {
    ElMessage.error((e as Error).message);
  }
}

onMounted(loadLines);
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button type="primary" @click="openCreate">
          <el-icon><Plus /></el-icon>&nbsp;新增联系人
        </el-button>
      </template>
    </PageHeader>

    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="产线负责人用于飞书异常通知 @"
      description="绑定产线后，该线出现「无产量但能耗超阈值」时会 @ 这里的飞书 open_id。open_id 可在飞书开放平台或群成员信息中获取。"
    />

    <TablePage
      :columns="columns"
      :fetch="adminApi.getEnergyUsers"
      :extra-query="extraQuery"
      keyword-placeholder="用户名 / 姓名 / 产线 / open_id"
      :op-width="150"
    >
      <template #filters>
        <el-select v-model="status" placeholder="全部状态" clearable style="width: 120px">
          <el-option label="启用" value="enabled" />
          <el-option label="停用" value="disabled" />
        </el-select>
      </template>

      <template #col-role="{ row }">
        <el-tag type="primary" size="small">{{ row.roleName }}</el-tag>
      </template>

      <template #col-status="{ row }">
        <el-tag :type="row.status === 'enabled' ? 'success' : 'info'" size="small">
          {{ row.status === 'enabled' ? '启用' : '停用' }}
        </el-tag>
      </template>

      <template #op="{ row }">
        <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
        <el-button link type="danger" @click="remove(row)">删除</el-button>
      </template>
    </TablePage>

    <el-dialog v-model="dialogVisible" :title="editing ? `编辑联系人 · ${editing.username}` : '新增联系人'" width="560px">
      <el-form label-width="110px" label-position="right">
        <el-form-item label="用户名" required>
          <el-input v-model="form.username" placeholder="唯一标识，如 zhangsan" />
        </el-form-item>
        <el-form-item label="姓名">
          <el-input v-model="form.nickname" />
        </el-form-item>
        <el-form-item label="绑定产线">
          <el-select
            v-model="form.lineCodes"
            multiple
            clearable
            filterable
            placeholder="可绑定多条产线"
            style="width: 100%"
          >
            <el-option
              v-for="l in lines"
              :key="l.code"
              :label="`${l.name}（${l.code}）`"
              :value="l.code"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="飞书 open_id">
          <el-input v-model="form.feishuOpenId" placeholder="ou_xxxxxxxxxxxx" />
        </el-form-item>
        <el-form-item label="角色">
          <el-select v-model="form.roleName" style="width: 100%">
            <el-option label="产线操作员" value="产线操作员" />
            <el-option label="能源管理员" value="能源管理员" />
            <el-option label="超级管理员" value="超级管理员" />
            <el-option label="只读用户" value="只读用户" />
          </el-select>
        </el-form-item>
        <el-form-item label="手机号">
          <el-input v-model="form.phone" />
        </el-form-item>
        <el-form-item label="邮箱">
          <el-input v-model="form.email" />
        </el-form-item>
        <el-form-item label="状态">
          <el-radio-group v-model="form.status">
            <el-radio-button value="enabled">启用</el-radio-button>
            <el-radio-button value="disabled">停用</el-radio-button>
          </el-radio-group>
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.mb-16 { margin-bottom: 16px; }
</style>
