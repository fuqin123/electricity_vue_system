# 前端 E2E / AI 浏览器验证（v1.11.0）

目标站点默认是**部署机** `http://10.113.2.106`（后台在 `/admin/` 子路径）。
两种执行方式：Playwright 脚本（可重复、出报告）或让 ZCode 桌面 agent
用浏览器工具按清单逐步操作（无需 Node 环境）。

## 一、环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `EEP_BASE_URL` | `http://10.113.2.106` | 站点地址 |
| `EEP_ADMIN_USER` | `admin` | 超管账号 |
| `EEP_ADMIN_PASSWORD` | — | 密码（必填） |
| `EEP_VIEWER_USER` / `EEP_VIEWER_PASSWORD` | — | viewer 账号（角色可见性用例） |
| `EEP_E2E_MUTATION` | 未设 | 设为 `1` 才执行会**改动数据**的用例（新建账号 / 批量确认） |

## 二、方式 A：Playwright 脚本（推荐，可重复）

```bash
cd frontend
pnpm add -D @playwright/test          # 依赖不入库，按需安装
pnpm exec playwright install chromium
EEP_BASE_URL=http://10.113.2.106 \
EEP_ADMIN_PASSWORD=你的密码 \
pnpm exec playwright test --config e2e/playwright.config.ts
# 带 HTML 报告：
pnpm exec playwright test --config e2e/playwright.config.ts --reporter=html && pnpm exec playwright show-report
```

只跑某一组：`... --config e2e/playwright.config.ts e2e/login.spec.ts`
会改数据的用例：`EEP_E2E_MUTATION=1 ... e2e/dashboard.spec.ts`

## 三、方式 B：让 ZCode 桌面 agent 用浏览器执行（无需 Node）

对 agent 说一段话即可（浏览器工具会打开真实页面、逐步操作、截图）：

> 用浏览器打开 http://10.113.2.106/admin/login ，用账号 admin / 密码 xxx
> 登录，按以下用例逐条验证，每条给出「通过 / 失败 + 截图」：
> 1. 登录页表单完整，错误密码有红色提示且不跳转；
> 2. 正确密码进入 /admin/dashboard，「本月累计用电」等卡片可见；
> 3. 点「导出」能下载 CSV 文件；
> 4. 侧边栏出现全部菜单分组（超管）；
> 5. 打开 /admin/system/role 三张角色卡片渲染正常；
> 6. 打开 /admin/system/accounts 能看到 admin 账号行；
> 7. 打开 /admin/alarm/realtime，「批量确认」「导出」按钮存在，导出可下载。
> 全程不要点确认类/删除类会改数据的按钮。

关键点：**把密码通过环境变量或消息给 agent，用例里写「验证什么」而不是「怎么点」**，
让 agent 自己找选择器；每条用例要求截图，报告才可信。

## 四、用例清单（与 spec 文件一一对应）

### 登录（login.spec.ts，只读）
| # | 用例 | 预期 |
|---|---|---|
| L1 | 打开 /admin/login | 表单完整（用户名 / 密码 / 登录按钮） |
| L2 | 访问站点根路径 / | 302 跳到 /admin/ |
| L3 | 错误密码登录 | 红色错误提示「用户名或密码错误…」，停留登录页 |
| L4 | 正确密码登录 | 进入 /admin/dashboard |
| L5 | 未登录直敲 /admin/system/accounts | 拦回登录页 |

### 数据中心 / 角色 / 账号（dashboard.spec.ts）
| # | 用例 | 预期 |
|---|---|---|
| D1 | 看板渲染 | 本月累计用电卡片、电力累计图、导出按钮可见 |
| D2 | 看板导出 | 触发 .csv 下载 |
| R1 | /admin/system/role | 三角色卡片 + 超管「不限制」提示 + 菜单树 |
| A1 | /admin/system/accounts | 账号表渲染，含 admin 行，无密码字段 |
| A2 | 【改数据】新建 viewer → viewer 登录 → 菜单受限（设备与采集/系统管理不可见）→ 直敲 /admin/device/meter 被拦回 → 超管停用该账号 | 全链路 |

### 实时告警（alarm.spec.ts）
| # | 用例 | 预期 |
|---|---|---|
| W1 | /admin/alarm/realtime | 「批量确认」「导出」按钮存在 |
| W2 | 告警导出 | 触发 .csv 下载 |
| W3 | 【改数据】勾选一条 → 批量确认 | 成功提示，列表刷新后该条消失 |

### 不可用浏览器验证、需另查的
| # | 项 | 验证方式 |
|---|---|---|
| X1 | VD200/VD204 整分回写 | 部署机 `docker logs -f eep-collector-production`，看回写日志时刻是否落在 :00/:10/:20 |
| X2 | 汇总对账告警 | 告警管理 → 历史告警，类别筛「汇总对账不一致」，或等 rollup 后核对 |

## 五、注意事项

- 对生产系统跑用例：**保持默认（只读）**；`EEP_E2E_MUTATION=1` 的用例会新建账号、
  确认告警，确认后再开。
- 角色管理页的「保存」按钮不进用例：改了 viewer 可见菜单会影响真实账号。
- 失败时 Playwright 留 trace / 截图在 `e2e/test-results/`，发给开发即可定位。
