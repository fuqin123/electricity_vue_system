<script setup lang="ts">
/**
 * RoleView —— 角色管理（v1.11.0 真实后端）
 *
 * 三档固定角色（super_admin / energy_admin / viewer），本页编辑「角色可见菜单」：
 *  · super_admin 恒为不限制，只读展示；
 *  · energy_admin / viewer 按菜单树勾选，保存到 admin_role_menu 表；
 *  · 保存后受影响账号需要重新登录才会拿到新清单（登录时下发）。
 * 菜单树与侧边栏同源（router/menu.ts），勾的是路径，后端不做菜单字典。
 *
 * ⚠ 仅超级管理员可操作（后端 403 兜底）；能源管理员进入本页只读。
 */
import { computed, onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { adminApi, type AdminAccount } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import { menuTree, type MenuNode } from '@/router/menu';
import { useAuthStore } from '@/stores/auth';

const auth = useAuthStore();
const loading = ref(false);
const saving = ref(false);

const ROLES = [
  { code: 'super_admin', name: '超级管理员', locked: true },
  { code: 'energy_admin', name: '能源管理员', locked: false },
  { code: 'viewer', name: '查看（只读）', locked: false }
] as const;

/** 每个角色勾选中的路径集合（后端 admin_role_menu 表） */
const checked = ref<Record<string, string[]>>({});
const dirty = ref<Record<string, boolean>>({});
/** 账号数量（角色卡片上展示「N 个账号在用」） */
const accounts = ref<AdminAccount[]>([]);

const canEdit = computed(() => auth.isSuperAdmin);

async function load() {
  loading.value = true;
  try {
    const [menus, accs] = await Promise.all([adminApi.getRoleMenus(), adminApi.getAccounts()]);
    checked.value = { ...menus };
    accounts.value = accs;
  } catch (e) {
    ElMessage.error((e as Error).message || '加载角色权限失败');
  } finally {
    loading.value = false;
  }
}

function countFor(code: string): number {
  return accounts.value.filter((a) => a.role === code).length;
}

function checkedOf(code: string): string[] {
  return checked.value[code] ?? [];
}

function onCheck(code: string, paths: string[]) {
  checked.value = { ...checked.value, [code]: paths };
  dirty.value = { ...dirty.value, [code]: true };
}

async function save(code: string) {
  saving.value = true;
  try {
    await adminApi.saveRoleMenus(code, checkedOf(code));
    dirty.value = { ...dirty.value, [code]: false };
    ElMessage.success(`已保存「${ROLES.find((r) => r.code === code)?.name}」的菜单权限；相关账号重新登录后生效`);
  } catch (e) {
    ElMessage.error((e as Error).message || '保存失败');
  } finally {
    saving.value = false;
  }
}

onMounted(load);
</script>

<template>
  <div>
    <PageHeader>
      <template #actions>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <el-alert
      class="mb-16"
      type="info"
      :closable="false"
      show-icon
      title="角色可见菜单在此配置；菜单隐藏只是展示层，写操作（修改采集配置等）在后端对只读角色一律拒绝。保存后相关账号重新登录生效。"
    />

    <div class="role-grid">
      <el-card v-for="r in ROLES" :key="r.code" class="role-card" shadow="never">
        <template #header>
          <div class="role-card__head">
            <span class="role-card__title">{{ r.name }}</span>
            <el-tag size="small" type="info">{{ r.code }}</el-tag>
            <el-tag size="small">{{ countFor(r.code) }} 个账号</el-tag>
            <el-button
              v-if="!r.locked"
              type="primary"
              size="small"
              :disabled="!canEdit || !dirty[r.code]"
              :loading="saving"
              @click="save(r.code)"
            >
              保存
            </el-button>
          </div>
        </template>

        <el-alert
          v-if="r.locked"
          type="success"
          :closable="false"
          title="超级管理员不限制菜单与写操作，无需配置。"
          class="mb-8"
        />
        <el-alert
          v-else-if="!canEdit"
          type="warning"
          :closable="false"
          title="仅超级管理员可编辑角色权限，当前为只读。"
          class="mb-8"
        />

        <el-tree
          v-if="!r.locked"
          :key="r.code + checkedOf(r.code).length + dirty[r.code]"
          :data="menuTree"
          show-checkbox
          node-key="path"
          default-expand-all
          :default-checked-keys="checkedOf(r.code)"
          :props="{ label: 'title', children: 'children' }"
          @check="(_n, { checkedKeys }) => onCheck(r.code, checkedKeys as string[])"
        />
        <div v-else class="role-card__locked">全部菜单与写操作</div>
      </el-card>
    </div>
  </div>
</template>

<style scoped lang="scss">
.role-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  align-items: start;
}

.role-card__head {
  display: flex;
  align-items: center;
  gap: 8px;

  .role-card__title {
    font-weight: 600;
  }

  button {
    margin-left: auto;
  }
}

.role-card__locked {
  color: var(--el-text-color-secondary);
  font-size: 13px;
  line-height: 1.8;
}

.mb-8 {
  margin-bottom: 8px;
}

.mb-16 {
  margin-bottom: 16px;
}
</style>
