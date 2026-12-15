/**
 * 菜单树 —— 侧边栏与面包屑的唯一数据源
 *
 * 约定：
 *  1. 与 router/index.ts 中的 path 一一对应，改菜单必须同步改路由。
 *  2. roles 为空表示所有已登录用户可见；非空则仅列出的角色可见（v1.10.0 起
 *     由后端登录态的真实角色驱动，`visibleMenuTree` 负责过滤）。
 *     ⚠ 前端隐藏只是「少展示」，真正的权限在后端中间件（/api/admin/* 的
 *       令牌校验 + viewer 写操作 403）；这里配置的是同一套角色编码。
 *
 * 角色编码（与后端 AdminUser.ROLE_CHOICES 一致）：
 *   super_admin 超级管理员 / energy_admin 能源管理员 / viewer 查看（只读）
 */

export interface MenuNode {
  /** 路由路径，同时作为菜单唯一 key */
  path: string;
  title: string;
  /** 图标名，见 utils/icons.ts */
  icon?: string;
  /** 子菜单；有值则为目录节点 */
  children?: MenuNode[];
  /** 允许访问的角色编码；为空表示不限制 */
  roles?: string[];
  /** 是否在侧边栏隐藏（如详情页入口） */
  hidden?: boolean;
}

export const menuTree: MenuNode[] = [
  { path: '/dashboard', title: '数据中心', icon: 'Odometer' },
  {
    path: '/production',
    title: '生产管理',
    icon: 'Grid',
    // 产线主数据 / 编码映射属于采集配置，查看角色不可见
    roles: ['super_admin', 'energy_admin'],
    children: [
      { path: '/production/line', title: '产线主数据', icon: 'List' },
      { path: '/production/product', title: '班次与产品', icon: 'Box' },
      { path: '/production/code-map', title: '编码映射', icon: 'Connection' }
    ]
  },
  {
    path: '/energy',
    title: '能源计量',
    icon: 'Lightning',
    children: [
      { path: '/energy/usage', title: '用量查询', icon: 'Search' },
      { path: '/energy/electric', title: '电计量', icon: 'DataLine' },
      { path: '/energy/water', title: '水计量', icon: 'DataAnalysis' },
      { path: '/energy/steam', title: '汽计量', icon: 'DataAnalysis' },
      { path: '/energy/report', title: '能源报表', icon: 'Document' }
    ]
  },
  {
    path: '/energy-config',
    title: '能源配置管理',
    icon: 'SetUp',
    roles: ['super_admin', 'energy_admin'],
    children: [
      { path: '/energy-config/standard-unit', title: '标准单耗配置', icon: 'DataLine' },
      { path: '/energy-config/price', title: '能源单价', icon: 'Tickets' },
      { path: '/energy-config/meter-binding', title: '能源计量绑定', icon: 'Connection' },
      { path: '/energy-config/production-binding', title: '产量计量绑定', icon: 'DataLine' }
    ]
  },
  {
    path: '/alarm',
    title: '告警管理',
    icon: 'Bell',
    children: [
      { path: '/alarm/realtime', title: '实时告警', icon: 'Warning' },
      { path: '/alarm/history', title: '历史告警', icon: 'Clock' },
      // 告警规则是采集相关配置，查看角色不可见
      { path: '/alarm/rule', title: '告警规则', icon: 'SetUp', roles: ['super_admin', 'energy_admin'] }
    ]
  },
  {
    path: '/device',
    title: '设备与采集',
    icon: 'Cpu',
    children: [
      // 计量点位 / 采集网关 / PLC 设备是采集配置，查看角色不可见；
      // 三个读数 / 质量查询页是只读，所有登录角色可见
      { path: '/device/meter', title: '计量点位', icon: 'DataAnalysis', roles: ['super_admin', 'energy_admin'] },
      { path: '/device/gateway', title: '采集网关', icon: 'Connection', roles: ['super_admin', 'energy_admin'] },
      { path: '/device/plc', title: 'PLC 设备', icon: 'Cpu', roles: ['super_admin', 'energy_admin'] },
      { path: '/device/readings', title: '仪表读数查询', icon: 'Histogram' },
      { path: '/device/plc-readings', title: 'PLC 历史读数', icon: 'Histogram' },
      { path: '/device/quality', title: '数据质量', icon: 'CircleCheck' }
    ]
  },
  { path: '/video', title: '视频监控', icon: 'VideoCamera' },
  {
    path: '/log',
    title: '日志管理',
    icon: 'Tickets',
    children: [
      { path: '/log/collect', title: '数据采集日志', icon: 'Refresh' },
      // 审计类日志仅管理员可见
      { path: '/log/operation', title: '操作审计日志', icon: 'Operation', roles: ['super_admin', 'energy_admin'] },
      { path: '/log/login', title: '登录日志', icon: 'Key', roles: ['super_admin', 'energy_admin'] }
    ]
  },
  {
    path: '/system',
    title: '系统管理',
    icon: 'Setting',
    roles: ['super_admin', 'energy_admin'],
    children: [
      // 后台登录账号（登录主体）仅超管可见；「用户管理」是通知联系人（飞书 @），能源管理员也可维护
      { path: '/system/accounts', title: '后台账号', icon: 'UserFilled', roles: ['super_admin'] },
      { path: '/system/user', title: '用户管理', icon: 'User' },
      { path: '/system/role', title: '角色管理', icon: 'UserFilled' },
      { path: '/system/menu', title: '菜单管理', icon: 'Menu' },
      { path: '/system/param', title: '系统参数', icon: 'Tools' },
      { path: '/system/feishu', title: '飞书通知', icon: 'Bell' },
      { path: '/system/dict', title: '数据字典', icon: 'Collection' }
    ]
  }
];

/** 扁平化菜单（用于按 path 查标题） */
export const flatMenu: MenuNode[] = menuTree.flatMap((m) => [m, ...(m.children ?? [])]);

/**
 * v1.11.0：按后端下发的「角色可见菜单路径」判定。
 * `'*'` = 不限制；分组路径在清单里 = 整组可见；叶子路径在清单里 = 该项可见。
 * menus 为空数组 = 后端未下发（如演示模式），回退到角色内置 roles 规则。
 */
function pathAllowed(path: string, menus: string[] | undefined): boolean | undefined {
  if (!menus?.length) return undefined; // 未下发 → 交给调用方兜底
  if (menus.includes('*')) return true;
  if (menus.includes(path)) return true;
  // 分组：任何子路径可见即整组可见（如 menus 有 /energy/usage 时 /energy 可见）
  return menus.some((m) => m.startsWith(path === '/' ? m : `${path}/`));
}

/** 某个菜单节点对「下发菜单清单」是否可见；未下发时返回 undefined（调用方兜底） */
export function nodeVisibleByMenus(
  node: MenuNode,
  menus: string[] | undefined
): boolean | undefined {
  const self = pathAllowed(node.path, menus);
  if (!node.children) return self;
  const childVisible = node.children.some((c) => {
    const v = nodeVisibleByMenus(c, menus);
    return v === undefined ? undefined : v;
  });
  if (self === true || childVisible === true) return true;
  if (self === false || childVisible === false) return false;
  return undefined;
}

/** 按下发清单过滤菜单树；未下发时返回 undefined（调用方按角色兜底） */
export function visibleMenuTreeByMenus(
  menus: string[] | undefined
): MenuNode[] | undefined {
  if (!menus?.length) return undefined;
  if (menus.includes('*')) return menuTree;
  const out: MenuNode[] = [];
  for (const node of menuTree) {
    const selfOk = pathAllowed(node.path, menus);
    if (!node.children) {
      if (selfOk) out.push(node);
      continue;
    }
    const children = node.children.filter((c) => pathAllowed(c.path, menus));
    if (selfOk && !children.length && !node.children.some((c) => pathAllowed(c.path, menus))) {
      // 分组自身在清单里但子项全被剔除 → 仍显示分组但无子项没有意义，跳过
      continue;
    }
    if (children.length) out.push({ ...node, children });
  }
  return out;
}

/** 路由级兜底：直接敲 URL 时按下发清单拦截；未下发返回 undefined（调用方兜底） */
export function canAccessByMenus(path: string, menus: string[] | undefined): boolean | undefined {
  const node = flatMenu.find((n) => n.path === path);
  if (!node) return true;
  return nodeVisibleByMenus(node, menus);
}

/** 某个菜单节点对指定角色是否可见（roles 空 = 不限制） */
export function nodeVisible(node: MenuNode, role: string | undefined): boolean {
  return !node.roles?.length || (role ? node.roles.includes(role) : false);
}

/** 按角色过滤后的菜单树：子项全部不可见的分组整组隐藏（v1.10.0） */
export function visibleMenuTree(role: string | undefined): MenuNode[] {
  return menuTree
    .map((node) => {
      if (!nodeVisible(node, role)) return null;
      if (!node.children) return node;
      const children = node.children.filter((c) => nodeVisible(c, role));
      return children.length ? { ...node, children } : null;
    })
    .filter((n): n is MenuNode => n !== null);
}

/** 角色 + 路径：路由级兜底校验（直接敲 URL 也要拦住） */
export function canAccess(path: string, role: string | undefined): boolean {
  const node = flatMenu.find((n) => n.path === path);
  if (!node) return true; // 非菜单路由（如详情页）不在菜单权限管辖内
  return nodeVisible(node, role);
}

/** 根据 path 生成面包屑，如 /energy/electric → ['能源计量', '电计量'] */
export function breadcrumbOf(path: string): string[] {
  for (const node of menuTree) {
    if (node.path === path) return [node.title];
    const child = node.children?.find((c) => c.path === path);
    if (child) return [node.title, child.title];
  }
  return [];
}
