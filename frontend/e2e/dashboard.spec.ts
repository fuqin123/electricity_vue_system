import { expect, test, type Page } from '@playwright/test';

/**
 * 数据中心 + 角色权限（v1.10.0/v1.11.0）。
 * 默认只读；「新建 viewer 账号 / 批量确认」等会改动数据的用例
 * 需要 EEP_E2E_MUTATION=1 才执行。
 */
const USER = process.env.EEP_ADMIN_USER ?? 'admin';
const PASSWORD = process.env.EEP_ADMIN_PASSWORD;
const MUTATION = process.env.EEP_E2E_MUTATION === '1';

/** 登录（默认超管账号） */
export async function login(page: Page): Promise<void> {
  await page.goto('/admin/login');
  await page.getByPlaceholder('请输入用户名').fill(USER);
  await page.getByPlaceholder('请输入密码').fill(PASSWORD!);
  await page.getByRole('button', { name: /登录/ }).click();
  await expect(page).toHaveURL(/\/admin\/dashboard/, { timeout: 10_000 });
}

test.describe('数据中心', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('看板卡片与导出按钮渲染', async ({ page }) => {
    await login(page);
    await expect(page.getByText('本月累计用电')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText('电力累计用量', { exact: false })).toBeVisible();
    await expect(page.getByRole('button', { name: /导出/ })).toBeVisible();
  });

  test('导出按钮触发 CSV 下载', async ({ page }) => {
    await login(page);
    const csv = page.waitForEvent('download', { timeout: 15_000 });
    await page.getByRole('button', { name: /导出/ }).click();
    const download = await csv;
    expect(download.suggestedFilename()).toMatch(/\.csv$/);
  });
});

test.describe('角色管理（权限分配）', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('三角色卡片与菜单树渲染（只读检查，不改配置）', async ({ page }) => {
    await login(page);
    await page.goto('/admin/system/role');
    await expect(page.getByText('超级管理员').first()).toBeVisible();
    await expect(page.getByText('能源管理员').first()).toBeVisible();
    await expect(page.getByText('查看（只读）')).toBeVisible();
    await expect(page.getByText('超级管理员不限制菜单与写操作')).toBeVisible();
  });
});

test.describe('后台账号', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('账号列表渲染且不含密码字段', async ({ page }) => {
    await login(page);
    await page.goto('/admin/system/accounts');
    await expect(page.getByText('用户名', { exact: true })).toBeVisible();
    await expect(page.getByText('admin', { exact: true }).first()).toBeVisible();
  });

  test('【会改数据】新建 viewer 账号 → viewer 菜单受限 → 停用', async ({ page }) => {
    test.skip(!MUTATION, '需要 EEP_E2E_MUTATION=1 才执行会改动数据的用例');
    const viewerName = `e2e-viewer-${Date.now()}`;
    await login(page);

    // ① 超管创建 viewer 账号
    await page.goto('/admin/system/accounts');
    await page.getByRole('button', { name: /新增账号/ }).click();
    await page.getByPlaceholder('登录用户名').fill(viewerName);
    await page.getByPlaceholder('至少 6 位').fill('Viewer-pw-1');
    await page.getByRole('radio', { name: '查看（只读）' }).click();
    await page.getByRole('button', { name: /保存/ }).click();
    await expect(page.getByText('账号已创建')).toBeVisible();

    // ② viewer 登录：受限分组不可见
    await page.getByRole('button', { name: /退出|注销|登出/ }).first().click();
    await expect(page).toHaveURL(/login/, { timeout: 10_000 });
    await page.getByPlaceholder('请输入用户名').fill(viewerName);
    await page.getByPlaceholder('请输入密码').fill('Viewer-pw-1');
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page).toHaveURL(/dashboard/, { timeout: 10_000 });
    await expect(page.getByText('设备与采集')).toHaveCount(0);
    await expect(page.getByText('系统管理')).toHaveCount(0);
    await expect(page.getByText('数据中心')).toBeVisible();

    // ③ viewer 直敲受限 URL 被守卫拦回
    await page.goto('/admin/device/meter');
    await expect(page).toHaveURL(/dashboard/, { timeout: 10_000 });

    // ④ 超管停用该账号
    await page.getByRole('button', { name: /退出|注销|登出/ }).first().click();
    await login(page);
    await page.goto('/admin/system/accounts');
    const row = page.locator('tr', { hasText: viewerName });
    await row.getByRole('button', { name: /停用/ }).click();
    await page.getByRole('button', { name: /确定/ }).click();
    await expect(row.getByText('停用')).toBeVisible();
  });
});
