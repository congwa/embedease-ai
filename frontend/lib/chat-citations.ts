/** 访客端只识别后端签发的知识库引用，主站和独立嵌入组件共用。 */
import type { ChatCitation } from "@/types/chat";

const citationPath =
  /^\/api\/v1\/knowledge\/citations\/[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\?token=[\w.-]{1,2048}$/i;

/** 不从回答正文推导链接，也不允许模型指定主机、其他 API 或下载参数。 */
function signedPath(value: unknown): value is string {
  return typeof value === "string" && citationPath.test(value);
}

/** 清理独立 SSE 事件、最终快照与历史记录中的重复或过时资料。 */
export function parseCitations(value: unknown): ChatCitation[] {
  if (!Array.isArray(value)) return [];
  const sources = new Map<string, ChatCitation>();
  for (const row of value) {
    if (!row || typeof row.label !== "string" || !/^S[1-9]\d*$/.test(row.label))
      continue;
    if (typeof row.title !== "string" || !row.title.trim()) continue;
    const deleted = row.deleted === true;
    const updated = row.source_updated === true;
    sources.set(row.label, {
      label: row.label,
      title: deleted ? "原文已删除" : row.title,
      excerpt:
        !deleted && !updated && typeof row.excerpt === "string"
          ? row.excerpt
          : null,
      source_url:
        !deleted && signedPath(row.source_url) ? row.source_url : null,
      source_updated: updated,
      deleted,
      notice:
        !deleted && typeof row.notice === "string" ? row.notice : undefined,
    });
  }
  return [...sources.values()];
}

export type CitationResult =
  | {
      status: "ready";
      text: string;
      title?: string;
      updated: boolean;
      notice?: string;
    }
  | { status: "gone" | "expired" | "error" };

/** 只取正文 JSON，拒绝重定向。凭证和服务器错误详情不会写入提示或本地缓存。 */
export async function loadCitation(
  apiBaseUrl: string,
  path: string,
  signal: AbortSignal,
): Promise<CitationResult> {
  if (!signedPath(path)) return { status: "error" };
  try {
    const response = await fetch(apiBaseUrl.replace(/\/$/, "") + path, {
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
      signal,
    });
    if (response.status === 410) return { status: "gone" };
    if (response.status === 401 || response.status === 403)
      return { status: "expired" };
    if (!response.ok) return { status: "error" };
    const data = await response.json();
    if (data?.deleted) return { status: "gone" };
    if (typeof data?.text !== "string" || !data.text.trim())
      return { status: "error" };
    return {
      status: "ready",
      text: data.text,
      title: typeof data.title === "string" ? data.title : undefined,
      updated: data.source_updated === true,
      notice: typeof data.notice === "string" ? data.notice : undefined,
    };
  } catch {
    return { status: "error" };
  }
}
