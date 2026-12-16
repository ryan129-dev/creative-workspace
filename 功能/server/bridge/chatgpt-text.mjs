/** Local-login ChatGPT Responses adapter for text & vision prompt assistance. */
import { safeProviderError } from './chatgpt-images.mjs';
import { readModels, validModelId, withModelFallback } from './model-config.mjs';

export class TextResponseError extends Error {
  constructor(code, message, diagnostics) {
    super(message);
    this.code = code;
    this.diagnostics = diagnostics;
  }
}

function extractTextFromResponseObject(obj) {
  if (!obj || typeof obj !== 'object') return '';
  if (typeof obj.output_text === 'string' && obj.output_text.trim()) {
    return obj.output_text.trim();
  }
  const outputs = Array.isArray(obj.output) ? obj.output : [];
  const parts = [];
  for (const item of outputs) {
    if (!item || typeof item !== 'object') continue;
    if (typeof item.text === 'string') parts.push(item.text);
    const content = Array.isArray(item.content) ? item.content : [];
    for (const block of content) {
      if (block && typeof block.text === 'string') {
        parts.push(block.text);
      }
    }
  }
  return parts.join('').trim();
}

const rejectionCodes = new Set(['content_filter', 'moderation_blocked', 'content_policy_violation', 'safety_violation']);

function checkTextOutcome(response, status, secrets) {
  const diagnostics = { route: 'responses', httpStatus: status };
  const reason = response?.incomplete_details?.reason;
  const upstream = safeProviderError(response, secrets);
  const refusal = Array.isArray(response?.output) && response.output.some(item =>
    Array.isArray(item?.content) && item.content.some(part => part?.type === 'refusal'));
  if (refusal || rejectionCodes.has(reason) || rejectionCodes.has(upstream.code)) {
    throw new TextResponseError('CONTENT_REJECTED', '本次文本请求被拒绝', diagnostics);
  }
  if (response?.status === 'incomplete') {
    throw new TextResponseError('INCOMPLETE_TEXT_RESPONSE', '文本回复未完整生成', diagnostics);
  }
  if (response?.status === 'failed' || response?.error) {
    throw new TextResponseError('TEXT_STREAM_ERROR',
      upstream.message ? `ChatGPT 文本生成失败：${upstream.message}` : 'ChatGPT 文本生成失败',
      { ...diagnostics, upstreamCode: upstream.code });
  }
}

export function parseResponsesOutput(contentType, bodyText, status, secrets = [], includeItems = false) {
  if (status < 200 || status >= 300) {
    let payload = {};
    try {
      payload = JSON.parse(bodyText);
    } catch {
      // ignore non-json error bodies
    }
    const upstream = safeProviderError(payload, secrets);
    const diagnostics = {
      route: 'responses',
      httpStatus: status,
      upstreamCode: upstream.code,
      upstreamMessage: upstream.message,
    };
    if (rejectionCodes.has(upstream.code)) {
      throw new TextResponseError('CONTENT_REJECTED', '本次文本请求被拒绝', diagnostics);
    }
    let message =
      status === 401
        ? '本机 ChatGPT 登录已失效，请重新登录'
        : status === 429
          ? 'ChatGPT 文本接口达到额度或并发限制，请稍后再试'
          : status >= 500
            ? 'ChatGPT 服务返回内部错误'
            : 'ChatGPT 文本接口未接受本次请求';
    if (upstream.code) message += `（${upstream.code}）`;
    if (upstream.message) message += `：${upstream.message}`;
    throw new TextResponseError(
      status === 401 ? 'AUTH_EXPIRED' : status === 429 ? 'RATE_LIMIT' : 'TEXT_API_ERROR',
      message,
      diagnostics,
    );
  }

  const isSse = (contentType || '').includes('text/event-stream') || bodyText.startsWith('event:') || bodyText.includes('\ndata:');
  if (!isSse) {
    let payload;
    try {
      payload = JSON.parse(bodyText);
    } catch {
      throw new TextResponseError('INVALID_TEXT_RESPONSE', 'ChatGPT 返回数据格式无效', { route: 'responses', httpStatus: status });
    }
    checkTextOutcome(payload, status, secrets);
    const extracted = extractTextFromResponseObject(payload);
    const items = includeItems && Array.isArray(payload.output) ? payload.output : [];
    if (!extracted && !items.some((item) => item?.type === 'function_call')) {
      throw new TextResponseError('EMPTY_TEXT_RESPONSE', 'ChatGPT 未返回有效文本内容', { route: 'responses', httpStatus: status });
    }
    return {
      text: extracted,
      ...(validModelId(payload.model) ? { reportedModel: payload.model } : {}),
      ...(includeItems ? { items } : {}),
      diagnostics: { route: 'responses', httpStatus: status },
    };
  }

  const deltas = [];
  const doneItems = [];
  let completedItems;
  let streamEnded = false;
  let completedText = '';
  let reportedModel;
  for (const rawLine of bodyText.split(/\r?\n/)) {
    if (!rawLine.startsWith('data:')) continue;
    const payloadStr = rawLine.slice(5).trim();
    if (payloadStr === '[DONE]') {
      streamEnded = true;
      continue;
    }
    if (!payloadStr) continue;
    let evt;
    try {
      evt = JSON.parse(payloadStr);
    } catch {
      continue;
    }
    if (evt.type === 'response.refusal.delta' || evt.type === 'response.refusal.done'
        || evt.part?.type === 'refusal') {
      throw new TextResponseError('CONTENT_REJECTED', '本次文本请求被拒绝', { route: 'responses', httpStatus: status });
    }
    if (evt.type === 'response.incomplete') {
      checkTextOutcome({ ...evt.response, status: 'incomplete' }, status, secrets);
    }
    if (evt.type === 'response.output_item.done' && evt.item) {
      checkTextOutcome({ output: [evt.item] }, status, secrets);
    }
    if (evt.type === 'response.output_text.delta' && typeof evt.delta === 'string') {
      deltas.push(evt.delta);
    } else if (includeItems && evt.type === 'response.output_item.done' && evt.item) {
      doneItems.push(evt.item);
    } else if ((evt.type === 'response.completed' || evt.type === 'response.done') && evt.response) {
      checkTextOutcome(evt.response, status, secrets);
      streamEnded = true;
      completedText = extractTextFromResponseObject(evt.response);
      if (validModelId(evt.response.model)) reportedModel = evt.response.model;
      if (includeItems && Array.isArray(evt.response.output)) completedItems = evt.response.output;
    } else if (evt.type === 'error' || evt.type === 'response.failed') {
      checkTextOutcome({ ...(evt.error ? evt : evt.response), status: 'failed' }, status, secrets);
    }
  }

  if (!streamEnded) {
    throw new TextResponseError('INCOMPLETE_TEXT_RESPONSE', '文本回复连接中断，未收到完成标记', { route: 'responses', httpStatus: status });
  }
  const finalText = completedText || deltas.join('').trim();
  const items = completedItems ?? doneItems;
  if (!finalText && !items.some((item) => item?.type === 'function_call')) {
    throw new TextResponseError('EMPTY_TEXT_RESPONSE', 'ChatGPT 未返回有效文本内容', { route: 'responses', httpStatus: status });
  }
  return {
    text: finalText,
    ...(reportedModel ? { reportedModel } : {}),
    ...(includeItems ? { items } : {}),
    diagnostics: { route: 'responses', httpStatus: status },
  };
}

export async function runLocalSkillTurn({ auth, instructions, input, tools, toolChoice, policy }, fetchImpl = fetch) {
  return requestLocalResponse(auth, {
    instructions, input, tools,
    ...(toolChoice ? { tool_choice: toolChoice } : {}),
  }, fetchImpl, policy, true);
}

export async function generateTextWithLocalChatGPT(
  { auth, instructions, prompt, images = [], policy },
  fetchImpl = fetch,
) {
  const content = [{ type: 'input_text', text: prompt }];
  for (const image_url of images) {
    content.push({ type: 'input_image', image_url });
  }
  return requestLocalResponse(auth, {
    instructions,
    input: [{ role: 'user', content }],
  }, fetchImpl, policy);
}

async function requestLocalResponse(auth, body, fetchImpl, policy, includeItems = false) {
  return withModelFallback(policy ?? readModels().text, (model) =>
    fetchLocalResponse(auth, { ...body, model }, fetchImpl, includeItems));
}

async function fetchLocalResponse(auth, body, fetchImpl, includeItems) {
  const response = await fetchImpl('https://chatgpt.com/backend-api/codex/responses', {
    method: 'POST',
    redirect: 'error',
    signal: AbortSignal.timeout(120000),
    headers: {
      Authorization: 'Bearer ' + auth.token,
      'ChatGPT-Account-ID': auth.account,
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      originator: 'codex_cli_rs',
      'User-Agent': 'codex_cli_rs/0.156.1',
    },
    body: JSON.stringify({ ...body, store: false, stream: true }),
  });
  return parseResponsesOutput(
    response.headers.get('content-type') || '',
    await response.text(),
    response.status,
    [auth.token, auth.account],
    includeItems,
  );
}
