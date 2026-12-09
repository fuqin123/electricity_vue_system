<script setup lang="ts">
/**
 * FeishuView —— 飞书通知配置（v1.9.0）
 *
 * 应用 ID / 密钥 / 群聊 ID 落库后由 `feishu` 容器建立长连接；
 * 异常规则：某个小时没有产量，但用电 / 用水 / 用汽超过阈值 → 发卡片并 @ 产线负责人。
 */
import { onMounted, reactive, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { adminApi, type FeishuConfigPayload, type FeishuAlertLogRow, type PageQuery, type PageResult } from '@eep/shared';
import PageHeader from '@/components/PageHeader.vue';
import TablePage from '@/components/TablePage.vue';
import type { TableColumn } from '@/components/table-types';

const loading = ref(false);
const saving = ref(false);
const testing = ref(false);
const config = reactive<FeishuConfigPayload>({
  appId: '',
  appSecret: '',
  hasSecret: false,
  chatId: '',
  enabled: false,
  electricThreshold: 0,
  waterThreshold: 0,
  steamThreshold: 0
});

async function loadConfig() {
  loading.value = true;
  try {
    Object.assign(config, await adminApi.getFeishuConfig());
    // 密钥不回显，输入框保持为空；hasSecret 用于提示
    config.appSecret = '';
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    loading.value = false;
  }
}

async function save() {
  saving.value = true;
  try {
    const res = await adminApi.saveFeishuConfig({ ...config });
    Object.assign(config, res);
    config.appSecret = '';
    ElMessage.success('飞书通知配置已保存');
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    saving.value = false;
  }
}

async function sendTest() {
  testing.value = true;
  try {
    await adminApi.testFeishu();
    ElMessage.success('测试消息已发送，请到飞书群查看');
  } catch (e) {
    ElMessage.error((e as Error).message);
  } finally {
    testing.value = false;
  }
}

const logColumns: TableColumn[] = [
  { prop: 'sentAt', label: '发送时间', width: 170, mono: true },
  { prop: 'energy', label: '能源', width: 80, slot: 'col-energy' },
  { prop: 'lineCode', label: '产线', width: 100 },
  { prop: 'date', label: '日期', width: 110, mono: true },
  { prop: 'hour', label: '小时', width: 80, slot: 'col-hour' },
  { prop: 'usage', label: '用量', width: 110, mono: true },
  { prop: 'output', label: '产量（标箱）', width: 120, mono: true },
  { prop: 'threshold', label: '阈值', width: 110, mono: true }
];

function fetchLogs(query: PageQuery): Promise<PageResult<FeishuAlertLogRow>> {
  return adminApi.getFeishuAlertLogs(query);
}

const energyLabel: Record<string, string> = { electric: '电', water: '水', steam: '汽' };

onMounted(loadConfig);
</script>

<template>
  <div>
    <PageHeader />

    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="mb-16"
      title="飞书异常通知"
      description="当某个小时没有产量、但用电 / 用水 / 用汽超过阈值时，向配置的群聊发送卡片；卡片会 @ 对应产线负责人。应用凭据修改后需重启 feishu 容器。"
    />

    <el-card v-loading="loading" shadow="never" class="mb-16">
      <template #header>
        <div class="card-head">
          <span>飞书应用配置</span>
          <el-switch v-model="config.enabled" active-text="开启异常通知" inactive-text="关闭" />
        </div>
      </template>

      <el-form label-width="120px" label-position="right" style="max-width: 720px">
        <el-form-item label="应用 ID">
          <el-input v-model="config.appId" placeholder="cli_xxxxxxxxxxxx" />
        </el-form-item>
        <el-form-item label="应用密钥">
          <el-input
            v-model="config.appSecret"
            type="password"
            show-password
            :placeholder="config.hasSecret ? '已设置，留空表示不修改' : '请输入应用密钥'"
          />
        </el-form-item>
        <el-form-item label="群聊 ID">
          <el-input v-model="config.chatId" placeholder="oc_xxxxxxxxxxxx" />
        </el-form-item>

        <el-divider content-position="left">异常判断阈值</el-divider>
        <el-form-item label="产线用电阈值">
          <el-input-number v-model="config.electricThreshold" :min="0" :precision="3" :step="10" />
          <span class="form-hint">kWh / 小时；该产线该小时产量为 0 且用电超过此值时提醒</span>
        </el-form-item>
        <el-form-item label="全车间用水阈值">
          <el-input-number v-model="config.waterThreshold" :min="0" :precision="3" :step="1" />
          <span class="form-hint">t / 小时；全车间该小时产量为 0 且用水超过此值时提醒</span>
        </el-form-item>
        <el-form-item label="全车间用汽阈值">
          <el-input-number v-model="config.steamThreshold" :min="0" :precision="3" :step="1" />
          <span class="form-hint">t / 小时；全车间该小时产量为 0 且用汽超过此值时提醒</span>
        </el-form-item>
        <el-form-item label=" ">
          <span class="form-hint">阈值为 0 表示该类通知不启用。</span>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :loading="saving" @click="save">保存配置</el-button>
          <el-button :loading="testing" @click="sendTest">发送测试消息</el-button>
          <el-button @click="loadConfig">刷新</el-button>
        </el-form-item>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <template #header><span>最近通知记录</span></template>
      <TablePage
        :columns="logColumns"
        :fetch="fetchLogs"
        keyword-placeholder="按产线 / 日期检索"
        :page-size="20"
      >
        <template #col-energy="{ row }">{{ energyLabel[row.energy] || row.energy }}</template>
        <template #col-hour="{ row }">{{ String(row.hour).padStart(2, '0') }}:00</template>
      </TablePage>
    </el-card>
  </div>
</template>

<style scoped lang="scss">
.mb-16 { margin-bottom: 16px; }
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.form-hint {
  margin-left: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
