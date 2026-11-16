# 节点 Worker 受控重启浏览器验收

## 范围

本记录对应 `scripts/browser_node_restart.mjs`。脚本启动真实 Chromium，访问本机已运行的前端 `http://127.0.0.1:5173/#settings`，并只通过 Playwright 路由替身响应 `/api/v1/**`。它不请求真实 Worker、设备或本地账号数据，因此不能替代后端的真实重启生命周期验收。

## 执行方式与结果

2026-11-16 执行：

```sh
PLAYWRIGHT_MODULE="$PWD/frontend/node_modules/playwright/index.mjs" node scripts/browser_node_restart.mjs
```

输出：

```json
{"passed":true,"viewports":[1440,390,320],"posts":2,"statusQueries":4,"mockedApiOnly":true}
```

## 已验收合同

- 1440、390、320 宽度均展示在线已登记节点的重启入口；离线节点按钮禁用，`accepting=false` 的暂停准入节点仍可操作。
- 二次确认取消时没有 POST；确认后每个目标节点仅发送一次带 `Idempotency-Key` 的 POST。
- `ACCEPTED` 显示“节点已受理”，不会显示“新进程已健康”；状态查询返回 `COMPLETED` 后才显示健康完成。
- `FAILED` 显示失败状态与服务端原因；模拟状态查询 503 时保留请求号并通过“重新查询节点重启状态”使用同一请求号再次查询。
- 设置页卸载会撤销尚未确认的对话，且进行中请求在首次状态查询后不再保留定时轮询或提交旧请求。
- 三个视口的页面根元素无横向溢出；320 宽表格以内部横向滚动保留操作列可达性。

## 截图

- `output/playwright/node-restart/node-restart-1440x900.png`
- `output/playwright/node-restart/node-restart-390x900.png`
- `output/playwright/node-restart/node-restart-320x900.png`
