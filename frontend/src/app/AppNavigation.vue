<script setup lang="ts">
// 应用壳层只展示导航和会话入口；领域页签、权限过滤及数据加载仍由 App 装配。
import type { Component } from "vue";
import {
  ChevronRight,
  BookOpen,
  Bell,
  KeyRound,
  LogOut,
  PanelLeftClose,
  PanelLeftOpen,
  Terminal,
} from "lucide-vue-next";

defineProps<{
  authenticated: boolean;
  items: { key: string; label: string; icon: Component }[];
  activeTab: string;
  sidebarCollapsed: boolean;
  pendingRegistrations: number;
  displayName?: string;
  lastUpdated: string;
}>();
const emit = defineEmits<{
  navigate: [key: string];
  toggleSidebar: [];
  openPassword: [];
  openAnnouncements: [];
  logout: [];
}>();
</script>

<template>
  <aside v-if="authenticated" class="sidebar">
    <div class="sidebar-brand">
      <span class="brand-mark"><Terminal :size="23" /></span>
      <div><strong>设备日志服务</strong><small>LOG RECORD</small></div>
    </div>
    <div class="nav-caption">工作空间</div>
    <nav role="tablist" aria-label="工作空间导航" class="side-nav">
      <button
        v-for="item in items"
        :key="item.key"
        role="tab"
        :aria-label="item.label"
        :title="sidebarCollapsed ? item.label : undefined"
        :aria-selected="activeTab === item.key"
        :class="{ active: activeTab === item.key }"
        @click="emit('navigate', item.key)"
      >
        <component :is="item.icon" :size="18" />
        <span>{{ item.label }}</span>
        <el-badge
          v-if="item.key === 'access' && pendingRegistrations > 0"
          :value="pendingRegistrations"
          class="navigation-pending-badge"
        />
        <ChevronRight v-if="activeTab === item.key" :size="14" />
      </button>
    </nav>
    <div class="sidebar-footer">
      <a href="/manuals" target="_blank" rel="noopener" class="manual-link" aria-label="使用手册" title="使用手册"><BookOpen :size="18" /><span>使用手册</span></a>
      <span><i /> 已连接控制台</span>
    </div>
  </aside>
  <div class="main-column">
    <header class="topbar">
      <div v-if="authenticated" class="breadcrumb">
        <el-tooltip :content="sidebarCollapsed ? '展开导航栏' : '折叠导航栏'"
          ><el-button
            text
            :icon="sidebarCollapsed ? PanelLeftOpen : PanelLeftClose"
            :aria-label="sidebarCollapsed ? '展开导航栏' : '折叠导航栏'"
            :aria-expanded="!sidebarCollapsed"
            @click="emit('toggleSidebar')" /></el-tooltip
        ><span>工作空间</span><ChevronRight :size="14" /><strong>{{
          items.find((item) => item.key === activeTab)?.label
        }}</strong>
      </div>
      <div v-else class="brand">
        <Terminal :size="22" /><span>设备日志服务</span>
      </div>
      <div v-if="authenticated" class="topbar-actions">
        <a href="/manuals" target="_blank" rel="noopener" class="mobile-manual-link" aria-label="使用手册"><BookOpen :size="18" /></a>
        <el-button text :icon="Bell" aria-label="历史公告" @click="emit('openAnnouncements')">公告</el-button>
        <span class="refresh-time">{{ displayName }}</span
        ><span v-if="lastUpdated" class="refresh-time"
          >任务更新 {{ lastUpdated }}</span
        ><el-tooltip content="修改密码"
          ><el-button
            text
            :icon="KeyRound"
            aria-label="修改密码"
            @click="emit('openPassword')" /></el-tooltip
        ><el-tooltip content="退出控制台"
          ><el-button
            text
            :icon="LogOut"
            aria-label="退出"
            @click="emit('logout')"
        /></el-tooltip>
      </div>
      <a v-else href="/manuals" target="_blank" rel="noopener" class="login-manual-link"><BookOpen :size="18" />使用手册</a>
    </header>
    <slot />
  </div>
</template>
<style scoped>
.login-manual-link, .mobile-manual-link { display: inline-flex; align-items: center; gap: 8px; color: #17786d; text-decoration: none; white-space: nowrap; }
.manual-link { min-height: 38px; border-radius: 6px; }
.manual-link:hover, .login-manual-link:hover { color: #087f72; background: #eef7f5; }
.mobile-manual-link { display: none; }
:global(.sidebar-collapsed) .sidebar-footer { display: grid; padding: 18px 0 0; }
:global(.sidebar-collapsed) .sidebar-footer > span, :global(.sidebar-collapsed) .manual-link span { display: none; }
:global(.sidebar-collapsed) .manual-link { justify-content: center; }
@media (max-width: 760px) { .mobile-manual-link { display: inline-flex; } :global(.sidebar-collapsed) .sidebar-footer { display: none; } }
</style>
