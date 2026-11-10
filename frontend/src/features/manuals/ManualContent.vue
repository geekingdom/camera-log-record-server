<script setup lang="ts">
// 使用 Markdown 既有的严格渲染器；HTML 从独立无脚本沙箱加载，避免正文取得宿主权限。
import AnnouncementContent from "../announcements/AnnouncementContent.vue";
import type { Manual } from "./api";
import { publicManualApi } from "./api";

const props = defineProps<{ manual: Manual; markdown?: string }>();
</script>

<template>
  <AnnouncementContent
    v-if="props.manual.format === 'markdown'"
    class="manual-markdown"
    :body="props.markdown ?? props.manual.body ?? ''"
    :image-base-url="publicManualApi.assetBaseUrl(props.manual.id)"
  />
  <iframe
    v-else
    class="manual-html"
    :src="props.manual.contentUrl || publicManualApi.contentUrl(props.manual.id)"
    :title="`${props.manual.title} 内容`"
    sandbox=""
  />
</template>

<style scoped>
.manual-html { display: block; width: 100%; min-height: 72vh; border: 0; background: #fff; }
.manual-markdown :deep(h1), .manual-markdown :deep(h2), .manual-markdown :deep(h3) { color: #203336; line-height: 1.35; }
.manual-markdown :deep(a) { color: #18756d; }
</style>
