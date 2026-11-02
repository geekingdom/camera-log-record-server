import { afterEach, describe, expect, it, vi } from "vitest";
import { registrationApi } from "./registrationApi";

afterEach(() => vi.unstubAllGlobals());

describe("注册申请 API 合同", () => {
  it("提交四个申请字段且不触碰会话令牌", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => null });
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      id: "request-1", status: "PENDING", createdAt: "2026-11-02T08:00:00+08:00",
    }), { status: 201 }));
    vi.stubGlobal("fetch", fetch);

    await registrationApi.apply({
      displayName: "张三", username: "zhangsan", password: "password-123", confirmPassword: "password-123",
    });

    expect(fetch.mock.calls[0][0]).toBe("/api/v1/auth/registrations");
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
      displayName: "张三", username: "zhangsan", password: "password-123", confirmPassword: "password-123",
    });
  });

  it("保留审批筛选、版本和可选权限字段", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => null });
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ items: [], total: 0, page: 2, pageSize: 20 })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "request id", status: "APPROVED" })));
    vi.stubGlobal("fetch", fetch);

    await registrationApi.list(2, 20, { status: "PENDING", username: "zhang", start: "2026-11-01T00:00:00+08:00" });
    await registrationApi.review("request id", { version: 3, decision: "APPROVE", scopes: ["tasks:write"], permissionsExpiresOn: null });

    expect(fetch.mock.calls[0][0]).toContain("status=PENDING");
    expect(fetch.mock.calls[0][0]).toContain("username=zhang");
    expect(fetch.mock.calls[1][0]).toBe("/api/v1/users/registration-requests/request%20id/review");
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
      version: 3, decision: "APPROVE", scopes: ["tasks:write"], permissionsExpiresOn: null,
    });
  });
});
