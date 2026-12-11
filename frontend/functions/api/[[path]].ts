/**
 * Cloudflare Pages Function — 同源 API 代理。
 *
 * 浏览器不再持有 FRONTEND_API_KEY：本函数在服务端把 key 注入转发请求，
 * key 只存在于 Cloudflare Pages 的加密环境变量里，仓库与前端 bundle 都不含它。
 *
 * 路由：/api/*  →  https://api.fi-strategy-assistant-website.website/api/*
 *
 * 环境变量（在 Cloudflare Pages → Settings → Environment variables 配置）：
 * - FRONTEND_API_KEY（必填，加密）：与后端 .env 里的 FRONTEND_API_KEY 一致
 * - ORIGIN_API（可选）：上游源站，不含路径，默认 https://api.fi-strategy-assistant-website.website
 */

interface Env {
  FRONTEND_API_KEY: string;
  ORIGIN_API?: string;
}

interface Context {
  request: Request;
  env: Env;
}

const DEFAULT_ORIGIN = "https://api.fi-strategy-assistant-website.website";
const ALLOWED_METHODS = new Set(["GET", "POST", "PATCH", "DELETE"]);

export const onRequest = async ({ request, env }: Context): Promise<Response> => {
  if (!env.FRONTEND_API_KEY) {
    return new Response("FRONTEND_API_KEY 未在 Cloudflare Pages 环境变量中配置", { status: 500 });
  }
  if (!ALLOWED_METHODS.has(request.method)) {
    return new Response("Method Not Allowed", { status: 405 });
  }

  const url = new URL(request.url);
  const origin = env.ORIGIN_API || DEFAULT_ORIGIN;
  const target = new URL(url.pathname + url.search, origin);

  // 只透传必要请求头：鉴权由本函数注入，浏览器带来的 X-API-Key / Cookie / Origin 一律不带
  const headers = new Headers();
  headers.set("X-API-Key", env.FRONTEND_API_KEY);
  const clientId = request.headers.get("X-Client-Id");
  if (clientId) headers.set("X-Client-Id", clientId);
  const contentType = request.headers.get("Content-Type");
  if (contentType) headers.set("Content-Type", contentType);

  const init: RequestInit = { method: request.method, headers, redirect: "manual" };
  if (request.method !== "GET" && request.method !== "HEAD") {
    init.body = await request.arrayBuffer();
  }

  const upstream = await fetch(target.toString(), init);

  // SSE 必须流式透传，不能缓冲；只保留必要响应头，避免 content-length / content-encoding 错配
  const out = new Headers();
  const upstreamType = upstream.headers.get("Content-Type");
  if (upstreamType) out.set("Content-Type", upstreamType);
  const cacheControl = upstream.headers.get("Cache-Control");
  if (cacheControl) out.set("Cache-Control", cacheControl);

  return new Response(upstream.body, { status: upstream.status, headers: out });
};
