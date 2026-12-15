import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';
import { TOKEN_KEY, USER_KEY } from '@eep/shared';
import { canAccess, canAccessByMenus } from './menu';
import { ElMessage } from 'element-plus';
import AdminLayout from '@/layout/AdminLayout.vue';

/**
 * 后台管理路由（history 模式）
 *
 * ⚠ 部署要求：Nginx / Apache 需配置 history 回退（try_files / FallbackResource），
 *   否则刷新子路由会 404。详见 docs/02-版本部署-Linux.md。
 *
 * 本期为框架阶段：路由、菜单、页面骨架、跳转全部打通，业务函数留空。
 */
const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/login/LoginView.vue'),
    meta: { title: '登录', public: true }
  },
  {
    path: '/',
    component: AdminLayout,
    redirect: '/dashboard',
    children: [
      {
        path: 'dashboard',
        name: 'dashboard',
        component: () => import('@/views/dashboard/DashboardView.vue'),
        meta: { title: '数据中心', desc: '车间能源与产量总览，数据每 60 秒自动刷新' }
      },

      /* ── 生产管理 ── */
      {
        path: 'production/line',
        name: 'production-line',
        component: () => import('@/views/production/LineListView.vue'),
        meta: { title: '产线主数据', desc: '维护产线编号、产品、额定产能与计量点位绑定关系' }
      },
      {
        path: 'production/product',
        name: 'production-product',
        component: () => import('@/views/production/ProductView.vue'),
        meta: { title: '班次与产品', desc: '班次时段定义与产品主数据' }
      },
      {
        path: 'production/code-map',
        name: 'production-code-map',
        component: () => import('@/views/production/CodeMapView.vue'),
        meta: { title: '编码映射', desc: '品相 / 容量 / 入数 PLC 编码对照与标准入数' }
      },

      /* ── 能源计量 ── */
      {
        path: 'energy/usage',
        name: 'energy-usage',
        component: () => import('@/views/energy/UsageQueryView.vue'),
        meta: { title: '用量查询' },
      },
      {
        path: 'energy/electric',
        name: 'energy-electric',
        component: () => import('@/views/energy/ElectricView.vue'),
        meta: { title: '电计量', desc: '产线配电柜智能电表的整点电量与单位电耗' }
      },
      {
        path: 'energy/water',
        name: 'energy-water',
        component: () => import('@/views/energy/WaterView.vue'),
        meta: { title: '水计量', desc: '车间进水总表数据（仅车间级，不可拆分至线别）' }
      },
      {
        path: 'energy/steam',
        name: 'energy-steam',
        component: () => import('@/views/energy/SteamView.vue'),
        meta: { title: '汽计量', desc: '车间蒸汽总表数据（需带温压补偿）' }
      },
      {
        path: 'energy/report',
        name: 'energy-report',
        component: () => import('@/views/energy/ReportView.vue'),
        meta: { title: '能源报表', desc: '日报 / 周报 / 月报 / 年报模板与生成记录' }
      },

      /* ── 能源配置管理（独立于系统配置）── */
      {
        path: 'energy-config',
        name: 'energy-config',
        redirect: '/energy-config/standard-unit',
        meta: { title: '能源配置管理', desc: '能源单价与标准单耗等前提设置' },
        children: [
          {
            path: 'standard-unit',
            name: 'energy-config-standard-unit',
            component: () => import('@/views/energy/StandardUnitView.vue'),
            meta: { title: '标准单耗配置', desc: '按车间 / 产线 / 瓶型容量维护电、水、汽标准单耗' }
          },
          {
            path: 'price',
            name: 'energy-config-price',
            component: () => import('@/views/energy/EnergyPriceView.vue'),
            meta: { title: '能源单价', desc: '电价 / 水价 / 汽价，供成本折算使用' }
          },
          {
            path: 'meter-binding',
            name: 'energy-config-meter-binding',
            component: () => import('@/views/energy/MeterBindingView.vue'),
            meta: {
              title: '能源计量绑定',
              desc: '按车间 / 类型 / 设备绑定能源计量点，供电、水、汽计量页按设备查询'
            }
          },
          {
            path: 'production-binding',
            name: 'energy-config-production-binding',
            component: () => import('@/views/energy/ProductionBindingView.vue'),
            meta: {
              title: '产量计量绑定',
              desc: '按车间 / 类型 / 设备绑定 PLC 产量点位，指定对应产线与是否计入产量'
            }
          }
        ]
      },
      /* ── 告警管理 ── */
      {
        path: 'alarm/realtime',
        name: 'alarm-realtime',
        component: () => import('@/views/alarm/RealtimeView.vue'),
        meta: { title: '实时告警', desc: '未处理告警，支持批量确认' }
      },
      {
        path: 'alarm/history',
        name: 'alarm-history',
        component: () => import('@/views/alarm/HistoryView.vue'),
        meta: { title: '历史告警', desc: '所有告警记录与处理结果回溯' }
      },
      {
        path: 'alarm/rule',
        name: 'alarm-rule',
        component: () => import('@/views/alarm/RuleView.vue'),
        meta: { title: '告警规则', desc: '阈值与触发条件配置' }
      },

      /* ── 设备与采集 ── */
      {
        path: 'device/meter',
        name: 'device-meter',
        component: () => import('@/views/device/MeterView.vue'),
        meta: { title: '计量点位', desc: '电 / 水 / 汽 / 气 计量点位的协议、地址与系数' }
      },
      {
        path: 'device/gateway',
        name: 'device-gateway',
        component: () => import('@/views/device/GatewayView.vue'),
        meta: { title: '采集网关', desc: '网关在线状态与心跳监控' }
      },
      {
        path: 'device/plc',
        name: 'device-plc',
        component: () => import('@/views/device/PlcView.vue'),
        meta: { title: 'PLC 设备', desc: 'S7-200 SMART 产量采集设备与点位（支持模拟联调）' }
      },
      {
        path: 'device/plc-readings',
        name: 'device-plc-readings',
        component: () => import('@/views/device/PlcReadingQueryView.vue'),
        meta: { title: 'PLC 历史读数', desc: 'PLC 原始读数与小时差值查询，用于现场排障' }
      },
      {
        path: 'device/quality',
        name: 'device-quality',
        component: () => import('@/views/device/QualityView.vue'),
        meta: { title: '数据质量', desc: '各产线整点数据的应报 / 实收 / 缺失统计' }
      },
      {
        path: 'device/readings',
        name: 'device-readings',
        component: () => import('@/views/device/ReadingQueryView.vue'),
        meta: { title: '仪表读数查询', desc: '按时间 / 网关 / 仪表查原始累计读数（排查倍率与断讯）' }
      },

      /* ── 视频监控 ── */
      {
        path: 'video',
        name: 'video',
        component: () => import('@/views/video/VideoView.vue'),
        meta: { title: '视频监控', desc: 'RTSP 转流网关状态与通道配置' }
      },

      /* ── 日志管理 ── */
      {
        path: 'log/collect',
        name: 'log-collect',
        component: () => import('@/views/log/CollectLogView.vue'),
        meta: { title: '数据采集日志', desc: '任务开始 / 结束时间、执行结果与影响行数' }
      },
      {
        path: 'log/operation',
        name: 'log-operation',
        component: () => import('@/views/log/OperationLogView.vue'),
        meta: { title: '操作审计日志', desc: '关键操作的作者、时间、对象与结果' }
      },
      {
        path: 'log/login',
        name: 'log-login',
        component: () => import('@/views/log/LoginLogView.vue'),
        meta: { title: '登录日志', desc: '登录来源、终端与失败原因' }
      },

      /* ── 系统管理 ── */
      {
        path: 'system/accounts',
        name: 'system-accounts',
        component: () => import('@/views/system/AccountView.vue'),
        meta: { title: '后台账号', desc: '登录账号与角色分配（仅超级管理员）' }
      },
      {
        path: 'system/user',
        name: 'system-user',
        component: () => import('@/views/system/UserView.vue'),
        meta: { title: '用户管理', desc: '账号、角色归属与状态（正式环境走统一身份认证）' }
      },
      {
        path: 'system/role',
        name: 'system-role',
        component: () => import('@/views/system/RoleView.vue'),
        meta: { title: '角色管理', desc: '角色定义与菜单 / 按钮权限分配' }
      },
      {
        path: 'system/menu',
        name: 'system-menu',
        component: () => import('@/views/system/MenuView.vue'),
        meta: { title: '菜单管理', desc: '菜单树结构、路由路径与可见性' }
      },
      {
        path: 'system/param',
        name: 'system-param',
        component: () => import('@/views/system/ParamView.vue'),
        meta: { title: '系统参数', desc: '能耗阈值、采集策略、大屏参数与运维策略' }
      },
      {
        path: 'system/feishu',
        name: 'system-feishu',
        component: () => import('@/views/system/FeishuView.vue'),
        meta: { title: '飞书通知', desc: '飞书应用配置、异常通知开关与发送记录' }
      },
      {
        path: 'system/dict',
        name: 'system-dict',
        component: () => import('@/views/system/DictView.vue'),
        meta: { title: '数据字典', desc: '枚举值统一维护，供下拉与状态展示引用' }
      }
    ]
  },

  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/error/NotFound.vue'),
    meta: { title: '页面不存在', public: true }
  }
];

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes,
  scrollBehavior: () => ({ top: 0 })
});

/**
 * 登录态守卫（v1.10.0）：本地 token + 菜单角色兜底校验。
 * ⚠ 真正的权限执行在后端中间件（/api/admin/* 令牌校验 + viewer 写 403），
 *   这里拦的是「直接敲受限 URL」的体验层；角色从 localStorage 的用户信息里取，
 *   登录时写入（401 时由 shared/api 统一清理并回登录页）。
 */
router.beforeEach((to) => {
  if (to.meta?.public) return true;
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) return { name: 'login', query: { redirect: to.fullPath } };
  let role: string | undefined;
  let menus: string[] | undefined;
  try {
    const raw = localStorage.getItem(USER_KEY);
    const info = raw ? (JSON.parse(raw) as { role?: string; menus?: string[] }) : undefined;
    role = info?.role;
    menus = info?.menus;
  } catch {
    role = undefined;
  }
  // v1.11.0：优先按后端下发的菜单清单拦；未下发时回退角色内置规则
  const allowed = menus?.length ? canAccessByMenus(to.path, menus) : canAccess(to.path, role);
  if (allowed === false) {
    ElMessage.warning('当前账号无权访问该页面');
    return { path: '/dashboard' };
  }
  return true;
});

router.afterEach((to) => {
  const base = '能源产效管理系统';
  document.title = to.meta?.title ? `${to.meta.title as string} · ${base}` : base;
});

export default router;
