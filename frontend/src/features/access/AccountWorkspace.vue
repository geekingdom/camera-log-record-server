<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { registrationApi } from "../../shared/registrationApi";
import UserManager from "./UserManager.vue";
import AccessManager from "./AccessManager.vue";
import IpPolicyManager from "./IpPolicyManager.vue";
import RegistrationManager from "./RegistrationManager.vue";
import type { SessionUser } from "../../shared/api";
defineProps<{ isAdmin: boolean; currentUser?: SessionUser }>();
const tab = ref("users");
const pendingRegistrations = ref(0);
let pendingGeneration = 0;
async function refreshPendingRegistrations() {
  const generation = ++pendingGeneration;
  try {
    const page = await registrationApi.list(1, 1, { status: "PENDING" });
    if (generation === pendingGeneration) pendingRegistrations.value = page.total;
  } catch {
    // 目录暂时不可读时不显示旧数字，避免把已处理申请误报为待审批。
    if (generation === pendingGeneration) pendingRegistrations.value = 0;
  }
}
onMounted(() => void refreshPendingRegistrations());
onBeforeUnmount(() => { pendingGeneration += 1; });
</script>
<template>
  <section v-if="isAdmin">
    <el-tabs v-model="tab"
      ><el-tab-pane label="用户账号" name="users"><UserManager :current-user="currentUser" /></el-tab-pane
      ><el-tab-pane name="registrations"><template #label>注册申请<el-badge v-if="pendingRegistrations" :value="pendingRegistrations" class="pending-badge" /></template><RegistrationManager v-if="tab === 'registrations'" @changed="refreshPendingRegistrations" /></el-tab-pane
      ><el-tab-pane label="第三方服务账号" name="tokens"
        ><AccessManager /></el-tab-pane
      ><el-tab-pane label="IP 访问控制" name="ip"
        ><IpPolicyManager /></el-tab-pane
    ></el-tabs>
  </section>
  <AccessManager v-else :is-admin="false" />
</template>
<style scoped>
.pending-badge { margin-left: 8px; }
</style>
