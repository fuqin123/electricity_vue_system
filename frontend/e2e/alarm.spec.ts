import { expect, test, type Page } from '@playwright/test';

/**
 * 实时告警：批量确认 + 导出（v1.11.0）。
 * 默认只做只读检查（按钮 / 列表渲染）；「批量确认」会改数据，
 * 需要 EEP_E2E_MUTATION=1 且环境里恰好有未处理告警时才执行。
 */
const USER = process.env.EEP_ADMIN_USER ?? 'admin';
const PASSWORD = process.env.EEP_ADMIN_PASSWORD;
const MUTATION = process.env.EEP_E2E_MUTATION === '1';

async function login(page: Page): Promise<void> {
  await page.goto('/admin/login');
  await page.getByPlaceholder('请输入用户名').fill(USER);
  await page.getByPlaceholder('请输入密码').fill(PASSWORD!);
  await page.getByRole('button', { name: /登录/ }).click();
  await expect(page).toHaveURL(/dashboard/, { timeout: 10_000 });
}

test.describe('实时告警', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('告警页渲染，批量确认 / 导出按钮存在', async ({ page }) => {
    await login(page);
    await page.goto('/admin/alarm/realtime');
    await expect(page.getByRole('button', { name: /批量确认/ })).toBeVisible();
    await expect(page.getByRole('button', { name: /导出/ })).toBeVisible();
  });

  test('告警清单导出为 CSV（只读）', async ({ page }) => {
    await login(page);
    await page.goto('/admin/alarm/realtime');
    const download = page.waitForEvent('download', { timeout: 15_000 });
    await page.getByRole('button', { name: /导出/ }).click();
    const file = await download;
    expect(file.suggestedFilename()).toMatch(/\.csv$/);
  });

  test('【会改数据】勾选告警并批量确认', async ({ page }) => {
    test.skip(!MUTATION, '需要 EEP_E2E_MUTATION=1 才执行会改动数据的用例');
    await login(page);
    await page.goto('/admin/alarm/realtime');
    // 勾选第一行
    const firstRow = page.locator('tbody tr').first();
    await firstRow.locator('.el-checkbox').click();
    await page.getByRole('button', { name: /批量确认/ }).click();
    await page.getByRole('button', { name: /确定/ }).click();
    await expect(page.locator('.el-message--success')).toBeVisible();
  });
});
