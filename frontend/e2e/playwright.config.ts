import { defineConfig, devices } from '@playwright/test';

/**
 * 前端 E2E 配置（v1.11.0）—— 默认指向**部署机**（10.113.2.106）。
 *
 * 环境变量：
 *   EEP_BASE_URL        默认 http://10.113.2.106 （部署机）
 *   EEP_ADMIN_USER      默认 admin
 *   EEP_ADMIN_PASSWORD  登录密码（必填，用例里有断言）
 *   EEP_VIEWER_USER / EEP_VIEWER_PASSWORD  viewer 账号（角色可见性用例用）
 *   EEP_E2E_MUTATION    设为 1 才允许会改动数据的用例（批量确认 / 新建账号），
 *                       默认只做只读检查，避免污染生产数据
 */
export default defineConfig({
  testDir: '.',
  outputDir: 'test-results',
  timeout: 30_000,
  retries: process.env.CI ? 1 : 0,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: process.env.EEP_BASE_URL ?? 'http://10.113.2.106',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    locale: 'zh-CN',
    ...devices['Desktop Chrome']
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }]
});
