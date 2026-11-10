// 前端唯一入口：组件由构建插件按需引入；服务和 loading 指令样式在此显式保留。
import { createApp } from "vue";
import "element-plus/es/components/loading/style/css";
import "element-plus/es/components/message/style/css";
import "element-plus/es/components/message-box/style/css";
import "./shared/styles.css";
// 使用手册独立启动，公开阅读不依赖平台会话恢复或采集工作区的初始化请求。
const entry = window.location.pathname.replace(/\/$/, "") === "/manuals"
  ? import("./features/manuals/ManualPage.vue")
  : import("./app/App.vue");
void entry.then(({ default: component }) => createApp(component).mount("#app"));
