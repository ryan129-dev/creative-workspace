/** Local-login ChatGPT Images adapter (generations & edits). */
import crypto from 'node:crypto';
import { completePng, ImageResponseError } from './image-common.mjs';
import { readModels, validModelId, withModelFallback } from './model-config.mjs';

export const ALLOWED_SIZES = new Set(['864x1536', '1024x1536', '1024x1024', '1536x1024']);

export function safeProviderError(payload, secrets = []) {
  const error = payload?.error ?? payload ?? {};
  let message = typeof error === 'string' ? error : typeof error.message === 'string' ? error.message : '';
  for (const secret of secrets) {
    if (secret) message = message.split(secret).join('[redacted]');
  }
  message = message
    .replace(/Bearer\s+\S+/gi, 'Bearer [redacted]')
    .replace(/\beyJ[A-Za-z0-9_.-]{20,}/g, '[token]')
    .replace(/\bsk-[A-Za-z0-9_-]+/g, '[key]')
    .replace(/data:image\/[^\s"']+/g, '[image]')
    .replace(/https?:\/\/[^\s"']+/g, '[url]')
    .replace(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi, '[email]')
    .replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, '[request-id]');
  return {
    code: typeof error.code === 'string' && /^[a-zA-Z0-9_.-]{1,100}$/.test(error.code) ? error.code : '',
    message: message.slice(0, 350),
  };
}

export function decodeImageResponse(text, status, secrets = [], route = 'images/edits') {
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    throw new ImageResponseError(
      'INVALID_IMAGE_RESPONSE',
      `ChatGPT 图片接口未返回可用数据（HTTP ${status}）；执行结果待核对`,
      { route, httpStatus: status },
    );
  }
  if (status < 200 || status >= 300) {
    const upstream = safeProviderError(payload, secrets);
    const diagnostics = {
      route,
      httpStatus: status,
      upstreamCode: upstream.code,
      upstreamMessage: upstream.message,
    };
    if (/^(moderation_blocked|content_policy_violation)$/.test(upstream.code)) {
      const match = upstream.message.match(/safety_violations=\[([a-z_, ]{1,100})\]/i);
      const categories = match ? match[1].split(',').map((s) => s.trim()).filter(Boolean) : [];
      diagnostics.safetyCategories = categories;
      // Only a provider-attributed, exact excerpt of the input prompt identifies text.
      // Moderation categories and free-form error messages have no such attribution.
      const providerError = payload?.error;
      if (providerError?.param === 'prompt' && typeof providerError.rejected_prompt_excerpt === 'string'
          && providerError.rejected_prompt_excerpt.length <= 16000) {
        diagnostics.rejectedPromptExcerpt = providerError.rejected_prompt_excerpt;
      }
      throw new ImageResponseError(
        'CONTENT_REJECTED',
        '参考素材或本次组合未通过 ChatGPT 内容安全检查' +
          (categories.length ? '（' + categories.join('、') + '）' : '') +
          '；请调整提示词或参考素材，不会自动重试',
        diagnostics,
      );
    }
    let message =
      status === 401
        ? '本机 ChatGPT 登录已失效，请重新登录'
        : status === 429
          ? 'ChatGPT 图片接口达到额度或并发限制，请稍后手动再试'
          : status >= 500
            ? 'ChatGPT 图片服务返回内部错误，未取得成片'
            : 'ChatGPT 图片接口未接受本次请求';
    if (upstream.code) message += '（' + upstream.code + '）';
    if (upstream.message) message += '：' + upstream.message;
    throw new ImageResponseError(
      status === 401 ? 'AUTH_EXPIRED' : status === 429 ? 'IMAGE_RATE_LIMIT' : 'IMAGE_API_ERROR',
      message,
      diagnostics,
    );
  }
  const data = payload.data;
  if (!Array.isArray(data) || data.length !== 1 || typeof data[0]?.b64_json !== 'string') {
    throw new ImageResponseError(
      'MISSING_IMAGE_DATA',
      '图片接口没有返回最终图片；执行结果待核对，请勿重复提交',
      { route, httpStatus: status },
    );
  }
  const bytes = completePng(data[0].b64_json);
  if (!bytes) {
    throw new ImageResponseError(
      'INVALID_FINAL_IMAGE',
      '返回的最终图片不完整；执行结果待核对，请勿重复提交',
      { route, httpStatus: status },
    );
  }
  const reportedModel = [data[0].model, payload.model].find(validModelId);
  return {
    image: 'data:image/png;base64,' + bytes.toString('base64'),
    ...(reportedModel ? { reportedModel } : {}),
    diagnostics: { route, httpStatus: status, finalImages: 1 },
  };
}

export async function generateWithLocalChatGPT(
  { auth, prompt, references = [], size = '864x1536', policy, profile = 'standard' }, fetchImpl = fetch,
) {
  if (!policy) {
    const config = readModels();
    policy = ['draft', 'detail', 'legacy'].includes(profile) ? config[profile] ?? config.image : config.image;
  }
  const chosenSize = ALLOWED_SIZES.has(size) ? size : '864x1536';
  const hasRefs = Array.isArray(references) && references.length > 0;
  const route = hasRefs ? 'images/edits' : 'images/generations';
  const body = {
    prompt,
    size: chosenSize,
    quality: 'high',
    background: 'opaque',
    output_format: 'png',
    n: 1,
  };
  if (hasRefs) {
    body.images = references.map((image_url) => ({ image_url }));
  }
  return withModelFallback(policy, (model) => requestImage(auth, route, { ...body, model }, fetchImpl));
}

async function requestImage(auth, route, body, fetchImpl) {
  const response = await fetchImpl(`https://chatgpt.com/backend-api/codex/${route}`, {
    method: 'POST',
    redirect: 'error',
    signal: AbortSignal.timeout(240000),
    headers: {
      Authorization: 'Bearer ' + auth.token,
      'ChatGPT-Account-ID': auth.account,
      'Content-Type': 'application/json',
      Accept: 'application/json',
      originator: 'codex_cli_rs',
      'User-Agent': 'codex_cli_rs/0.156.1',
      'x-codex-image-turn-id': crypto.randomUUID(),
    },
    body: JSON.stringify(body),
  });
  const decoded = decodeImageResponse(await response.text(), response.status, [auth.token, auth.account], route);
  const headerModel = response.headers.get('openai-model') || response.headers.get('x-openai-model');
  if (!decoded.reportedModel && validModelId(headerModel)) decoded.reportedModel = headerModel;
  return decoded;
}
