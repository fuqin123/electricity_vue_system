import { defineConfig, devices } from '@playwright/test';

/**
 * 前端 E2E 配置（v1.10.0 脚手架）。
 *
 * 直接打后端地址（EEP_BASE_URL，默认 http://127.0.0.1:8000）—— 后台是
 * history 路由，Django 直连时子路径由 eep.urls 兜底不了，因此优先打
 * Nginx / 反代后的站点地址；调试 Django dev server 时先访问 /login 入口。
 */
export default defineConfig({
  testDir: '.',
  outputDir: 'test-results',
  timeout: 30_000,
  retries: process.env.CI ? 1 : 0,
  workers: 1, // 后台页面有 30s 接口缓存与滚动刷新，串行更稳
  reporter: [['list']],
  use: {
    baseURL: process.env.EEP_BASE_URL ?? 'http://127.0.0.1:8000',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    ...devices['Desktop Chrome']
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }]
});
