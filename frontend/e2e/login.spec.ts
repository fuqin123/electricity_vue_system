import { expect, test } from '@playwright/test';

const USER = process.env.EEP_ADMIN_USER ?? 'admin';
const PASSWORD = process.env.EEP_ADMIN_PASSWORD;

test.describe('登录（v1.10.0 真实账号体系）', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('登录页可达', async ({ page }) => {
    await page.goto('/login');
    await expect(page.getByRole('button', { name: /登录/ })).toBeVisible();
  });

  test('错误密码提示且不跳转', async ({ page }) => {
    await page.goto('/login');
    await page.getByPlaceholder('请输入用户名').fill(USER);
    await page.getByPlaceholder('请输入密码').fill('definitely-wrong');
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page.locator('.el-message--error')).toBeVisible();
    await expect(page).toHaveURL(/\/login/);
  });

  test('正确密码进入数据中心', async ({ page }) => {
    await page.goto('/login');
    await page.getByPlaceholder('请输入用户名').fill(USER);
    await page.getByPlaceholder('请输入密码').fill(PASSWORD!);
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 10_000 });
    await expect(page.getByText('数据中心')).toBeVisible();
  });
});
