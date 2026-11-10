<script setup lang="ts">
// 公开目录与正文不探测登录；仅独立管理入口验证身份，避免阅读受会话恢复影响。
import { onBeforeUnmount, onMounted, ref } from "vue";
import zhCn from "element-plus/es/locale/lang/zh-cn";
import { getToken } from "../../shared/api";
import ManualCatalog from "./ManualCatalog.vue";
import ManualDocument from "./ManualDocument.vue";
import ManualManager from "./ManualManager.vue";

const query = new URL(window.location.href).searchParams;
const managing = query.get("manage") === "1";
const selectedId = query.get("id") ?? undefined;
const admin = ref(false);
const checking = ref(managing);
let identity: AbortController | undefined;
let active = true;
async function refreshIdentity() {
  identity?.abort();
  const controller = new AbortController();
  identity = controller;
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const token = getToken();
    const response = await fetch("/api/v1/auth/me", {
      credentials: "same-origin", signal: controller.signal,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    const value = response.ok ? await response.json() : undefined;
    if (active && identity === controller) admin.value = value?.user?.isAdmin === true && value?.user?.mustChangePassword !== true;
  } catch {
    if (active && identity === controller) admin.value = false;
  } finally {
    clearTimeout(timeout);
    if (active && identity === controller) checking.value = false;
  }
}
function sessionExpired() { admin.value = false; }
function visibilityChanged() { if (managing && document.visibilityState === "visible") void refreshIdentity(); }
onMounted(() => {
  document.title = managing ? "管理使用手册" : "使用手册";
  if (managing) void refreshIdentity();
  window.addEventListener("auth-required", sessionExpired);
  document.addEventListener("visibilitychange", visibilityChanged);
});
onBeforeUnmount(() => {
  active = false;
  identity?.abort();
  window.removeEventListener("auth-required", sessionExpired);
  document.removeEventListener("visibilitychange", visibilityChanged);
});
</script>

<template>
  <el-config-provider :locale="zhCn">
    <main v-if="managing" class="manual-management">
      <header><div><h1>管理使用手册</h1><p>维护操作指南、上传文档与配套图片，并发布供所有用户阅读。</p></div><a href="/manuals" target="_blank" rel="noopener">查看公开目录</a></header>
      <el-skeleton v-if="checking" :rows="5" animated />
      <ManualManager v-else-if="admin" />
      <el-result v-else icon="warning" title="需要管理员登录" sub-title="请先登录具有管理权限的账户，再打开手册管理。"><template #extra><a href="/">返回登录平台</a></template></el-result>
    </main>
    <ManualDocument v-else-if="selectedId" :manual-id="selectedId" />
    <ManualCatalog v-else />
  </el-config-provider>
</template>

<style scoped>
.manual-management { max-width: 1440px; margin: 0 auto; padding: 32px 24px; }
.manual-management header { display: flex; justify-content: space-between; align-items: center; gap: 20px; margin-bottom: 28px; }
.manual-management h1 { margin: 0 0 10px; font-size: 26px; }
.manual-management p { margin: 0; color: #718083; line-height: 1.7; }
.manual-management a { color: #16796e; white-space: nowrap; }
@media(max-width: 600px) {
  .manual-management { padding: 20px 12px; }
  .manual-management header { flex-direction: column; align-items: flex-start; }
}
</style>
