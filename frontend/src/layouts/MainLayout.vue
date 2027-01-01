<template>
  <el-container class="layout">
    <!-- 桌面侧栏：可折叠；移动端用抽屉 -->
    <el-aside
      v-if="!isMobile"
      :width="collapsed ? '72px' : '244px'"
      class="aside"
      :class="{ collapsed }"
    >
      <div class="brand" :class="{ collapsed }">
        <div class="brand-icon">KB</div>
        <div v-if="!collapsed" class="brand-text">
          <div class="brand-name">企业知识库</div>
          <div class="brand-sub">Enterprise RAG</div>
        </div>
      </div>

      <el-menu
        :default-active="route.path"
        :collapse="collapsed"
        :collapse-transition="false"
        router
        class="menu"
        background-color="transparent"
        text-color="var(--kb-side-text)"
        active-text-color="#ffffff"
      >
        <el-menu-item index="/chat">
          <el-icon><ChatDotRound /></el-icon><template #title>问答工作台</template>
        </el-menu-item>
        <el-menu-item index="/agent">
          <el-icon><Cpu /></el-icon><template #title>Agent 工作台</template>
        </el-menu-item>
        <el-menu-item index="/documents">
          <el-icon><FolderOpened /></el-icon><template #title>知识库管理</template>
        </el-menu-item>
        <el-menu-item index="/tenants">
          <el-icon><OfficeBuilding /></el-icon><template #title>租户与配置</template>
        </el-menu-item>
        <el-menu-item v-if="auth.isAdmin" index="/users">
          <el-icon><UserFilled /></el-icon><template #title>账号管理</template>
        </el-menu-item>
        <el-menu-item v-if="auth.isAdmin" index="/audit">
          <el-icon><Tickets /></el-icon><template #title>审计日志</template>
        </el-menu-item>
        <el-menu-item index="/security">
          <el-icon><Lock /></el-icon><template #title>账号安全</template>
        </el-menu-item>
        <el-menu-item index="/evaluation">
          <el-icon><DataAnalysis /></el-icon><template #title>效果看板</template>
        </el-menu-item>
      </el-menu>

      <div class="aside-spacer" />
      <div v-if="!collapsed" class="index-card">
        <div class="index-label">
          <span class="pulse-dot" /> 当前索引
        </div>
        <div class="index-value mono" :title="namespace">{{ namespace || '加载中…' }}</div>
      </div>
      <button class="collapse-btn" :title="collapsed ? '展开侧栏' : '收起侧栏'" @click="toggleCollapse">
        <el-icon><component :is="collapseIcon" /></el-icon>
        <span v-if="!collapsed">收起侧栏</span>
      </button>
    </el-aside>

    <el-container class="content-wrap">
      <el-header class="header">
        <div class="header-left">
          <el-button v-if="isMobile" text class="icon-btn" @click="drawerOpen = true">
            <el-icon size="20"><Menu /></el-icon>
          </el-button>
          <div class="breadcrumb">
            <span class="crumb-root">工作台</span>
            <el-icon class="crumb-sep"><ArrowRight /></el-icon>
            <span class="crumb-current">{{ route.meta.title || '企业知识库' }}</span>
          </div>
        </div>
        <div class="header-right">
          <div class="status-pill"><span class="pulse-dot" /> 服务正常</div>
          <el-tag size="small" effect="plain" round class="tenant-tag">
            <el-icon><OfficeBuilding /></el-icon> {{ auth.tenantId }}
          </el-tag>
          <el-tag v-if="auth.isAdmin" size="small" type="warning" effect="light" round>管理员</el-tag>
          <el-dropdown trigger="click" @command="handleCommand">
            <div class="avatar-btn">
              <el-avatar :size="32" class="header-avatar">{{ (auth.username || auth.tenantId).slice(0, 1).toUpperCase() }}</el-avatar>
              <span v-if="auth.username" class="avatar-name">{{ auth.username }}</span>
              <el-icon class="avatar-caret"><ArrowDown /></el-icon>
            </div>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item disabled>
                  当前账号：{{ auth.username || '演示 token' }}
                </el-dropdown-item>
                <el-dropdown-item command="tenant">
                  <el-icon><OfficeBuilding /></el-icon> 当前租户：{{ auth.tenantId }}
                </el-dropdown-item>
                <el-dropdown-item command="docs" divided>
                  <el-icon><Document /></el-icon> 使用文档
                </el-dropdown-item>
                <el-dropdown-item command="logout" divided>
                  <el-icon><SwitchButton /></el-icon> 退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>

      <el-main class="main">
        <router-view />
      </el-main>
    </el-container>

    <!-- 移动端抽屉导航 -->
    <el-drawer v-model="drawerOpen" direction="ltr" size="244px" :with-header="false" class="mobile-drawer">
      <div class="drawer-brand">
        <div class="brand-icon">KB</div>
        <div>
          <div class="brand-name">企业知识库</div>
          <div class="brand-sub">Enterprise RAG</div>
        </div>
      </div>
      <el-menu :default-active="route.path" router class="drawer-menu" @click="drawerOpen = false">
        <el-menu-item index="/chat"><el-icon><ChatDotRound /></el-icon><span>问答工作台</span></el-menu-item>
        <el-menu-item index="/agent"><el-icon><Cpu /></el-icon><span>Agent 工作台</span></el-menu-item>
        <el-menu-item index="/documents"><el-icon><FolderOpened /></el-icon><span>知识库管理</span></el-menu-item>
        <el-menu-item index="/tenants"><el-icon><OfficeBuilding /></el-icon><span>租户与配置</span></el-menu-item>
        <el-menu-item v-if="auth.isAdmin" index="/users"><el-icon><UserFilled /></el-icon><span>账号管理</span></el-menu-item>
        <el-menu-item v-if="auth.isAdmin" index="/audit"><el-icon><Tickets /></el-icon><span>审计日志</span></el-menu-item>
        <el-menu-item index="/security"><el-icon><Lock /></el-icon><span>账号安全</span></el-menu-item>
        <el-menu-item index="/evaluation"><el-icon><DataAnalysis /></el-icon><span>效果看板</span></el-menu-item>
      </el-menu>
    </el-drawer>
  </el-container>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ChatDotRound, Cpu, FolderOpened, OfficeBuilding, DataAnalysis,
  Expand, Fold, Menu, ArrowRight, ArrowDown, Document, SwitchButton,
  UserFilled, Lock, Tickets,
} from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/auth'
import { getStats } from '@/api/resources'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const namespace = ref('')
const collapsed = ref(localStorage.getItem('kb_sidebar_collapsed') === '1')
const collapseIcon = computed(() => (collapsed.value ? Expand : Fold))
const isMobile = ref(window.innerWidth < 768)
const drawerOpen = ref(false)

function onResize() { isMobile.value = window.innerWidth < 768 }
function toggleCollapse() {
  collapsed.value = !collapsed.value
  localStorage.setItem('kb_sidebar_collapsed', collapsed.value ? '1' : '0')
}

function handleCommand(cmd: string) {
  if (cmd === 'logout') {
    auth.logout()
    router.push('/login')
  } else if (cmd === 'docs') {
    window.open('https://github.com/lzcdev/enterprise-kb#readme', '_blank')
  }
}

onMounted(async () => {
  window.addEventListener('resize', onResize)
  try {
    namespace.value = (await getStats()).namespace
  } catch {
    namespace.value = '—'
  }
})
onBeforeUnmount(() => window.removeEventListener('resize', onResize))
</script>

<style scoped>
.layout { height: 100vh; overflow: hidden; }

/* ---- 侧栏 ---- */
.aside {
  position: relative;
  background: linear-gradient(180deg, var(--kb-side-bg) 0%, var(--kb-side-bg-deep) 100%);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  transition: width 0.25s var(--kb-ease);
  z-index: 10;
}
.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 20px 18px;
  min-height: 76px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  white-space: nowrap;
}
.brand.collapsed { justify-content: center; padding: 20px 0; }
.brand-icon {
  width: 38px; height: 38px;
  flex-shrink: 0;
  border-radius: 11px;
  background: var(--kb-gradient-brand);
  color: #fff;
  font-weight: 800;
  font-size: 15px;
  letter-spacing: -0.03em;
  display: grid;
  place-items: center;
  box-shadow: 0 4px 14px rgba(99, 102, 241, 0.4);
}
.brand-name { color: #f8fafc; font-weight: 650; font-size: 15px; letter-spacing: -0.01em; }
.brand-sub { color: #64748b; font-size: 10px; margin-top: 2px; letter-spacing: 0.04em; }

.menu {
  border-right: none !important;
  background: transparent !important;
  flex: 1;
  padding: 12px 8px;
  --el-menu-bg-color: transparent;
  --el-menu-hover-bg-color: rgba(255, 255, 255, 0.06);
}
.menu :deep(.el-menu-item) {
  border-radius: 10px;
  margin-bottom: 4px;
  height: 44px;
  font-size: 14px;
  transition: all var(--kb-transition);
}
.menu :deep(.el-menu-item:hover) { background: rgba(255, 255, 255, 0.06) !important; }
.menu :deep(.el-menu-item.is-active) {
  background: linear-gradient(90deg, rgba(99, 102, 241, 0.28), rgba(168, 85, 247, 0.12)) !important;
  box-shadow: inset 3px 0 0 var(--kb-brand-500);
}
.menu :deep(.el-menu-item .el-icon) { font-size: 17px; }

.aside-spacer { flex: 1; }
.index-card {
  margin: 0 14px 12px;
  padding: 12px 14px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 10px;
}
.index-label {
  color: #64748b;
  font-size: 11px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.index-value {
  color: #cbd5e1;
  font-size: 10px;
  margin-top: 6px;
  word-break: break-all;
  line-height: 1.5;
}
.pulse-dot {
  width: 7px; height: 7px;
  border-radius: 50%;
  background: var(--kb-success);
  box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.6);
  animation: pulse 2s infinite;
  flex-shrink: 0;
  display: inline-block;
}
@keyframes pulse {
  70% { box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
  100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
}
.collapse-btn {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 14px 16px;
  padding: 10px 12px;
  background: transparent;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 9px;
  color: #94a3b8;
  font-size: 12px;
  cursor: pointer;
  transition: all var(--kb-transition);
  white-space: nowrap;
}
.collapse-btn:hover { background: rgba(255, 255, 255, 0.06); color: #fff; }
.collapsed .collapse-btn { justify-content: center; padding: 10px 0; }

/* ---- 顶栏 ---- */
.content-wrap { min-width: 0; }
.header {
  height: 68px;
  background: rgba(255, 255, 255, 0.88);
  backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--kb-border-light);
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 28px;
  z-index: 5;
}
.header-left, .header-right { display: flex; align-items: center; gap: 12px; }
.breadcrumb { display: flex; align-items: center; gap: 8px; font-size: 14px; }
.crumb-root { color: var(--kb-text-faint); }
.crumb-sep { color: var(--kb-text-faint); font-size: 12px; }
.crumb-current { color: var(--kb-text); font-weight: 600; }
.icon-btn { font-size: 20px; padding: 6px; }

.status-pill {
  display: flex; align-items: center; gap: 7px;
  padding: 5px 11px;
  background: #ecfdf5;
  border: 1px solid #d1fae5;
  border-radius: 999px;
  color: #047857;
  font-size: 12px;
  font-weight: 500;
}
.tenant-tag { display: inline-flex; align-items: center; gap: 4px; }
.avatar-btn { display: flex; align-items: center; gap: 4px; cursor: pointer; outline: none; }
.avatar-name { font-size: 13px; color: var(--kb-text); font-weight: 500; max-width: 110px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.header-avatar {
  background: var(--kb-gradient-brand);
  color: #fff;
  font-weight: 700;
  font-size: 14px;
}
.avatar-caret { color: var(--kb-text-faint); font-size: 12px; }

.main { background: var(--kb-bg); padding: 0; overflow: auto; }

/* ---- 移动端抽屉 ---- */
.drawer-brand {
  display: flex; align-items: center; gap: 12px;
  padding: 20px;
  background: linear-gradient(180deg, var(--kb-side-bg), var(--kb-side-bg-deep));
}
.drawer-menu { border-right: none; padding: 12px 8px; }
.drawer-menu :deep(.el-menu-item) { border-radius: 10px; margin-bottom: 4px; }

@media (max-width: 768px) {
  .header { padding: 0 12px; height: 56px; }
  .status-pill { display: none; }
  .header-right { gap: 6px; }
  .header-right :deep(.el-tag) { display: none; } /* 窄屏隐藏租户/管理员标签，头像下拉里仍可查看 */
  .breadcrumb { font-size: 13px; }
}
</style>
