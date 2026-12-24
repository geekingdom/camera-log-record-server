/** 新建资源和任务共用节点准入预检；服务端保存时仍是最终强制校验。 */
import { api } from "./api";

export async function requireAdmissionAvailability() {
  const availability = await api.admissionAvailability();
  if (!availability.available) throw new Error(availability.reason || "当前没有可接入的采集节点");
  return availability;
}
