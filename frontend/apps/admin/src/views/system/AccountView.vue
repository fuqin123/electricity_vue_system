<script setup lang="ts">
/**
 * AccountView —— 后台登录账号管理（v1.11.0，仅超级管理员）
 *
 * 与「用户管理」（通知联系人 / 飞书 @）是两回事：本页维护的是
 * /api/admin/* 的登录主体（admin_user 表）。用户名不可改；
 * 改密 / 停用会立刻踢下线（服务端清除该账号全部令牌）。
 * 后端同样只允许超级管理员操作（403 兜底）。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { adminApi, type AdminAccount } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import { useAuthStore } from '@/stores/auth';

const auth = useAuthStore();
const loading = ref(false);
const rows = ref<AdminAccount[]>([]);

const ROLES = [
  { value: 'super_admin', label: '超级管理员' },
  { value: 'energy_admin', label: '能源管理员' },
  { value: 'viewer', label: '查看（只读）' }
];

const dialogVisible = ref(false);
const saving = ref(false);
const mode = ref<'create' | 'edit'>('create');
const editing = ref<AdminAccount | null>(null);
const form = reactive({ username: '', nickname: '', password: '', role: 'viewer' });

const canManage = computed(() => auth.isSuperAdmin);

async function load() {
  loading.value = true;
  try {
    rows.value = await adminApi.getAccounts();
  } catch (e) {
    ElMessage.error((e as Error).message || '加载账号失败');
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  mode.value = 'create';
  editing.value = null;
  Object.assign(form, { username: '', nickname: '', password: '', role: 'viewer' });
  dialogVisible.value = true;
}

function openEdit(row: AdminAccount) {
  mode.value = 'edit';
  editing.value = row;
  Object.assign(form, { username: row.username, nickname: row.nickname, password: '', role: row.role });
  dialogVisible.value = true;
}

async function submit() {
  if (mode.value === 'create') {
    if (!form.username || form.password.length < 6) {
      ElMessage.warning('用户名必填，密码长度至少 6 位');
      return;
    }
    try {
      await adminApi.createAccount({
        username: form.username.trim(),
        password: form.password,
        nickname: form.nickname,
        role: form.role
      });
      ElMessage.success('账号已创建');
    } catch (e) {
      ElMessage.error((e as Error).message || '创建失败');
      return;
    }
  } else {
    try {
      const payload: { nickname?: string; role?: string; password?: string } = {
        nickname: form.nickname,
        role: form.role
      };
      if (form.password) payload.password = form.password;
      await adminApi.updateAccount(editing.value!.id, payload);
      ElMessage.success('已保存' + (form.password ? '（密码已更新并踢下线）' : ''));
    } catch (e) {
      ElMessage.error((e as Error).message || '保存失败');
      return;
    }
  }
  dialogVisible.value = false;
  await load();
}

async function toggleStatus(row: AdminAccount) {
  const disabling = row.status === 'enabled';
  const target = disabling ? 'disabled' : 'enabled';
  try {
    await ElMessageBox.confirm(
      disabling
        ? `停用「${row.username}」后该账号立即下线且无法登录。确认？`
        : `启用「${row.username}」？`,
      '账号状态',
      { type: 'warning' }
    );
  } catch {
    return;
  }
  try {
    await adminApi.updateAccount(row.id, { status: target });
    ElMessage.success(disabling ? '已停用' : '已启用');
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
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button v-if="canManage" type="primary" @click="openCreate">
          <el-icon><Plus /></el-icon>&nbsp;新增账号
        </el-button>
      </template>
    </PageHeader>

    <el-alert
      v-if="!canManage"
      class="mb-16"
      type="warning"
      :closable="false"
      show-icon
      title="后台账号管理仅超级管理员可用（后端同样拒绝），当前为只读。"
    />

    <el-table v-loading="loading" :data="rows" size="default">
      <el-table-column prop="username" label="用户名" min-width="160" />
      <el-table-column prop="nickname" label="姓名" min-width="130" />
      <el-table-column prop="roleName" label="角色" min-width="140">
        <template #default="{ row }">
          <el-tag :type="row.role === 'viewer' ? 'info' : 'primary'" size="small">{{ row.roleName }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="写权限" width="110">
        <template #default="{ row }">
          {{ row.role === 'viewer' ? '只读' : '可修改' }}
        </template>
      </el-table-column>
      <el-table-column prop="status" label="状态" width="100">
        <template #default="{ row }">
          <el-tag :type="row.status === 'enabled' ? 'success' : 'danger'" size="small">
            {{ row.status === 'enabled' ? '启用' : '停用' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="lastLoginAt" label="最近登录" min-width="180" />
      <el-table-column label="操作" width="200" fixed="right">
        <template #default="{ row }">
          <template v-if="canManage">
            <el-button
              link
              type="primary"
              :disabled="row.username === auth.user?.username"
              @click="openEdit(row)"
            >
              编辑
            </el-button>
            <el-button
              link
              :type="row.status === 'enabled' ? 'danger' : 'success'"
              :disabled="row.username === auth.user?.username"
              @click="toggleStatus(row)"
            >
              {{ row.status === 'enabled' ? '停用' : '启用' }}
            </el-button>
          </template>
          <span v-else>—</span>
        </template>
      </el-table-column>
      <template #empty>
        <el-empty description="暂无账号" :image-size="72" />
      </template>
    </el-table>

    <el-dialog
      v-model="dialogVisible"
      :title="mode === 'create' ? '新增后台账号' : `编辑账号：${editing?.username}`"
      width="460px"
    >
      <el-form label-width="90px">
        <el-form-item label="用户名">
          <el-input v-model="form.username" :disabled="mode === 'edit'" placeholder="登录用户名" />
        </el-form-item>
        <el-form-item label="姓名">
          <el-input v-model="form.nickname" placeholder="选填" />
        </el-form-item>
        <el-form-item :label="mode === 'create' ? '初始密码' : '新密码'">
          <el-input
            v-model="form.password"
            type="password"
            show-password
            :placeholder="mode === 'create' ? '至少 6 位' : '留空表示不改密码'"
          />
        </el-form-item>
        <el-form-item label="角色">
          <el-radio-group v-model="form.role">
            <el-radio v-for="r in ROLES" :key="r.value" :value="r.value">{{ r.label }}</el-radio>
          </el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>
