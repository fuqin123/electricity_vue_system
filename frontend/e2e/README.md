# 前端 E2E 测试（v1.10.0 脚手架）

> 本开发环境没有桌面环境，浏览器测试由主机 agent（ZCode 的 browser-use 工具）
> 或任意有桌面的机器执行。Playwright 规格（specs）写在仓库里可重复运行。

## 运行前提

1. 后端可达：`EEP_BASE_URL`（默认 `http://127.0.0.1:8000`，即 Django/gunicorn 地址）
2. 一个可登录的后台账号（默认种子 `admin` / 部署时设定的密码）
3. Playwright 就绪（依赖不入库，按需安装，避免 CI 冻结锁文件失败）：
   ```bash
   pnpm add -D @playwright/test
   pnpm exec playwright install chromium
   ```

## 运行

```bash
cd frontend
pnpm exec playwright test --config e2e/playwright.config.ts
```

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `EEP_BASE_URL` | `http://127.0.0.1:8000` | 后端（或反代后的站点）地址 |
| `EEP_ADMIN_USER` | `admin` | 登录账号 |
| `EEP_ADMIN_PASSWORD` | — | 登录密码（必须提供，规格里有断言） |

## 覆盖场景（spec 文件）

- `login.spec.ts` —— 登录页可达、错误密码提示、正确密码进入 /dashboard；
- `dashboard.spec.ts` —— 数据中心卡片与图表渲染、导出按钮触发下载请求；
- `role-menu.spec.ts` —— viewer 登录后侧边栏不出现「设备与采集 / 系统管理」等受限分组。

## 与 CI 的关系

CI 目前**不跑** E2E（需要可登录的后端与真实数据）；本目录供主机 agent 在
部署机上做自动化验收。接入 CI 时在 workflow 里加 `playwright` job 并启动
backend 服务即可。
