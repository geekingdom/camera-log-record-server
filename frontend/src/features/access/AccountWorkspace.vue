<script setup lang="ts">
import { ref } from "vue";
import UserManager from "./UserManager.vue";
import AccessManager from "./AccessManager.vue";
import IpPolicyManager from "./IpPolicyManager.vue";
import RegistrationManager from "./RegistrationManager.vue";
import type { SessionUser } from "../../shared/api";
defineProps<{ isAdmin: boolean; currentUser?: SessionUser; pendingRegistrations: number }>();
const emit = defineEmits<{ refreshPendingRegistrations: [] }>();
const tab = ref("users");
</script>
<template>
  <section v-if="isAdmin">
    <el-tabs v-model="tab"
      ><el-tab-pane label="用户账号" name="users"><UserManager :current-user="currentUser" /></el-tab-pane
      ><el-tab-pane name="registrations"><template #label>注册申请<el-badge v-if="pendingRegistrations" :value="pendingRegistrations" class="pending-badge" /></template><RegistrationManager v-if="tab === 'registrations'" @changed="emit('refreshPendingRegistrations')" /></el-tab-pane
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
