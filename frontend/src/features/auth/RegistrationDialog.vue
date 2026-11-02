<script setup lang="ts">
// 注册申请成功不建立会话；失败保留输入供修正，关闭时清除口令。
import { reactive, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import {
  registrationApi,
  type RegistrationApplication,
} from "../../shared/registrationApi";
import { registrationFormError } from "./registrationForm";
const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ "update:open": [value: boolean] }>();
const saving = ref(false);
const form = reactive<RegistrationApplication>({
  displayName: "",
  username: "",
  password: "",
  confirmPassword: "",
});
function clear() {
  form.displayName = "";
  form.username = "";
  form.password = "";
  form.confirmPassword = "";
}
function close() {
  clear();
  emit("update:open", false);
}
async function submit() {
  const error = registrationFormError(form);
  if (error) return ElMessage.warning(error);
  saving.value = true;
  try {
    await registrationApi.apply({
      ...form,
      displayName: form.displayName.trim(),
      username: form.username.trim(),
    });
    ElMessage.success("申请已提交，等待管理员审批");
    close();
  } catch (error) {
    ElMessage.error(
      error instanceof Error ? error.message : "提交注册申请失败",
    );
  } finally {
    saving.value = false;
  }
}
watch(
  () => props.open,
  (open) => {
    if (!open) clear();
  },
);
</script>
<template>
  <el-dialog
    :model-value="open"
    title="注册申请"
    width="min(460px, 94vw)"
    :close-on-click-modal="!saving"
    @update:model-value="close"
  >
    <el-form label-position="top">
      <el-form-item required
        ><template #label
          >显示名称
          <span class="field-hint">与公司 OA 中文名格式保持一致</span></template
        ><el-input
          v-model="form.displayName"
          aria-label="显示名称"
          placeholder="例如：张三（OA 中文名）"
          autocomplete="name"
          :disabled="saving"
      /></el-form-item>
      <el-form-item required
        ><template #label
          >用户名
          <span class="field-hint">与公司 OA 名拼音格式保持一致</span></template
        ><el-input
          v-model="form.username"
          aria-label="用户名"
          placeholder="例如：zhangsan（OA 名拼音）"
          autocomplete="username"
          :disabled="saving"
      /></el-form-item>
      <el-form-item label="密码" required
        ><el-input
          v-model="form.password"
          type="password"
          show-password
          autocomplete="new-password"
          :disabled="saving"
      /></el-form-item>
      <el-form-item label="确认密码" required
        ><el-input
          v-model="form.confirmPassword"
          type="password"
          show-password
          autocomplete="new-password"
          :disabled="saving"
      /></el-form-item>
    </el-form>
    <template #footer
      ><el-button :disabled="saving" @click="close">取消</el-button
      ><el-button type="primary" :loading="saving" @click="submit"
        >提交申请</el-button
      ></template
    >
  </el-dialog>
</template>
<style scoped>
.field-hint {
  color: #829095;
  font-size: 12px;
  font-weight: normal;
}
</style>
