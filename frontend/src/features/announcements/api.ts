// 公告独立合同与请求入口，复用平台身份和幂等键处理。
import { idempotencyKey, request } from "../../shared/api";
export interface AnnouncementSummary {
  id: string; title: string; publishAt: string | null;
  createdAt: string; updatedAt: string; createdBy: string; version: number;
  state: "DRAFT" | "SCHEDULED" | "PUBLISHED"; acknowledged: boolean;
}
export interface Announcement extends AnnouncementSummary { body: string }
export interface AnnouncementPage { items: AnnouncementSummary[]; total: number; page: number; pageSize: number }
export type AnnouncementImageMime = "image/png" | "image/jpeg" | "image/gif" | "image/webp";
export interface AnnouncementImage { id: string; url: string; mime: AnnouncementImageMime; size: number }
export const announcements = {
  latest: () => request<{ item: Announcement | null }>("/announcements/latest"),
  list: (page: number, manage: boolean) => request<AnnouncementPage>(`/announcements?page=${page}&pageSize=20&manage=${manage}`),
  detail: (id: string) => request<Announcement>(`/announcements/${id}`),
  save: (body: { title: string; body: string; publishAt: string | null; version?: number }, id?: string) =>
    request<Announcement>(id ? `/announcements/${id}` : "/announcements", {
      method: id ? "PATCH" : "POST", headers: { "Idempotency-Key": idempotencyKey() }, body: JSON.stringify(body),
    }),
  uploadImage: (data: string, mime: AnnouncementImageMime) => request<AnnouncementImage>("/announcement-images", {
    method: "POST", body: JSON.stringify({ data, mime }),
  }),
  acknowledge: (id: string) => request<Announcement>(`/announcements/${id}/acknowledge`, { method: "POST" }),
};
