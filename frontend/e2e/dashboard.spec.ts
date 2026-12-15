import { expect, test } from '@playwright/test';

const USER = process.env.EEP_ADMIN_USER ?? 'admin';
const PASSWORD = process.env.EEP_ADMIN_PASSWORD;

/** 登录一次并把会话存到 storageState（后续 spec 复用） */
export async function login(page: import('@playwright/test').Page): Promise<void> {
  await page.goto('/login');
  await page.getByPlaceholder('请输入用户名').fill(USER);
  await page.getByPlaceholder('请输入密码').fill(PASSWORD!);
  await page.getByRole('button', { name: /登录/ }).click();
  await expect(page).toHaveURL(/\/dashboard/, { timeout: 10_000 });
}

test.describe('数据中心（管理员会话）', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('看板卡片与导出按钮渲染', async ({ page }) => {
    await login(page);
    await expect(page.getByText('本月累计用电')).toBeVisible();
    await expect(page.getByRole('button', { name: /导出/ })).toBeVisible();
  });

  test('导出按钮触发 CSV 下载请求', async ({ page }) => {
    await login(page);
    const csvPromise = page.waitForResponse(
      (res) => res.url().includes('/api/admin/export/dashboard.csv'),
      { timeout: 10_000 }
    );
    await page.getByRole('button', { name: /导出/ }).click();
    const res = await csvPromise;
    expect(res.status()).toBe(200);
    expect(res.headers()['content-type']).toContain('text/csv');
  });
});

test.describe('角色可见性（v1.10.0 菜单按角色过滤）', () => {
  test.skip(!process.env.EEP_VIEWER_PASSWORD, '需要 EEP_VIEWER_PASSWORD 环境变量（viewer 账号）');

  test('viewer 侧边栏不含受限分组', async ({ page }) => {
    await page.goto('/login');
    await page.getByPlaceholder('请输入用户名').fill(process.env.EEP_VIEWER_USER ?? 'viewer');
    await page.getByPlaceholder('请输入密码').fill(process.env.EEP_VIEWER_PASSWORD!);
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 10_000 });
    await expect(page.getByText('设备与采集')).toHaveCount(0);
    await expect(page.getByText('能源配置管理')).toHaveCount(0);
    await expect(page.getByText('系统管理')).toHaveCount(0);
    await expect(page.getByText('数据中心')).toBeVisible();
  });
});
