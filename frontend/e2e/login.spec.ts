import { expect, test } from '@playwright/test';

/**
 * 登录鉴权（v1.10.0/v1.11.0）—— 后台部署在 /admin/ 子路径下。
 * 只读用例：错误密码不产生任何数据变更。
 */
const USER = process.env.EEP_ADMIN_USER ?? 'admin';
const PASSWORD = process.env.EEP_ADMIN_PASSWORD;

test.describe('登录', () => {
  test.skip(!PASSWORD, '需要 EEP_ADMIN_PASSWORD 环境变量');

  test('登录页可达且表单完整', async ({ page }) => {
    await page.goto('/admin/login');
    await expect(page).toHaveURL(/\/admin\/login/);
    await expect(page.getByPlaceholder('请输入用户名')).toBeVisible();
    await expect(page.getByPlaceholder('请输入密码')).toBeVisible();
    await expect(page.getByRole('button', { name: /登录/ })).toBeVisible();
  });

  test('直接访问根路径跳到后台', async ({ page }) => {
    await page.goto('/');
    await expect(page).toHaveURL(/\/admin/, { timeout: 10_000 });
  });

  test('错误密码有明确提示且不进入系统', async ({ page }) => {
    await page.goto('/admin/login');
    await page.getByPlaceholder('请输入用户名').fill(USER);
    await page.getByPlaceholder('请输入密码').fill('definitely-wrong');
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page.locator('.el-message--error')).toBeVisible();
    await expect(page).toHaveURL(/\/admin\/login/);
  });

  test('正确密码进入数据中心', async ({ page }) => {
    await page.goto('/admin/login');
    await page.getByPlaceholder('请输入用户名').fill(USER);
    await page.getByPlaceholder('请输入密码').fill(PASSWORD!);
    await page.getByRole('button', { name: /登录/ }).click();
    await expect(page).toHaveURL(/\/admin\/dashboard/, { timeout: 10_000 });
    await expect(page.getByText('数据中心', { exact: false }).first()).toBeVisible();
  });

  test('未登录直敲受保护路由会被守卫拦回登录页', async ({ page }) => {
    await page.goto('/admin/system/accounts');
    await expect(page).toHaveURL(/login/, { timeout: 10_000 });
  });
});
