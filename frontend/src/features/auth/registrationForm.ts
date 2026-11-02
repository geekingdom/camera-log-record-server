// 注册表单只做必填与密码确认校验；OA 名称格式仅提示，不在浏览器伪造身份验证。
import type { RegistrationApplication } from "../../shared/registrationApi";
export function registrationFormError(form: RegistrationApplication) {
  if (!form.displayName.trim()) return "请填写显示名称";
  if (!form.username.trim()) return "请填写用户名";
  if (!form.password) return "请填写密码";
  if (!form.confirmPassword) return "请确认密码";
  if (form.password !== form.confirmPassword) return "两次输入的密码不一致";
  return undefined;
}
