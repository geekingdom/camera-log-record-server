import { describe, expect, it } from "vitest";
import { registrationFormError } from "./registrationForm";

describe("注册申请表单", () => {
  it("空字段和确认密码不一致在请求前失败", () => {
    expect(registrationFormError({ displayName: "", username: "user", password: "password-123", confirmPassword: "password-123" })).toBe("请填写显示名称");
    expect(registrationFormError({ displayName: "张三", username: "user", password: "password-123", confirmPassword: "different-password" })).toBe("两次输入的密码不一致");
  });

  it("只接受四项均已填写且确认一致的申请", () => {
    expect(registrationFormError({ displayName: "张三", username: "zhangsan", password: "password-123", confirmPassword: "password-123" })).toBeUndefined();
  });
});
