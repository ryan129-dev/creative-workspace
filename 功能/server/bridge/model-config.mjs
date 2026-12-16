import { readFileSync } from 'node:fs';

export function readModels() {
  const file = process.env.STUDIO_MODELS_FILE || new URL('../models.json', import.meta.url);
  const config = JSON.parse(readFileSync(file, 'utf8'));
  const textProfiles = Object.fromEntries(
    Object.entries(config.textProfiles ?? { sol: config.text })
      .map(([name, policy]) => [name, modelPolicy(policy)]),
  );
  const defaultTextProfile = config.textProfiles ? (config.defaultTextProfile ?? 'sol') : 'sol';
  return {
    image: modelPolicy(config.image),
    detail: config.image.detail == null ? null : modelPolicy(config.image.detail),
    draft: config.image.draft == null ? null : modelPolicy(config.image.draft),
    legacy: config.image.legacy == null ? null : modelPolicy(config.image.legacy),
    defaultTextProfile,
    text: modelPolicy(textProfiles[defaultTextProfile]),
    textProfiles,
  };
}

export function validModelId(value) {
  return typeof value === 'string' && /^[a-zA-Z0-9_.-]{1,100}$/.test(value);
}

export function modelPolicy(config) {
  if (!validModelId(config?.primary) || !Array.isArray(config.fallbacks) || !config.fallbacks.every(validModelId)) {
    throw Error('本机模型配置无效');
  }
  return { primary: config.primary, fallbacks: [...new Set(config.fallbacks)].filter((id) => id !== config.primary) };
}

function explicitlyUnavailable(error) {
  if (error.code === 'CONTENT_REJECTED') return false;
  const { httpStatus, upstreamCode, upstreamMessage } = error.diagnostics || {};
  if (![400, 403, 404, 422].includes(httpStatus)) return false;
  if (/^(?:model_not_found|model_not_available|model_not_supported|unsupported_model|invalid_model|model_access_denied)$/i.test(upstreamCode || '')) return true;
  return /(?:\b(?:unsupported|invalid|unknown) model\b|\bmodel\b.{0,115}\b(?:not supported|not available|does not exist|not enabled)\b|\b(?:do not|don't) have access to (?:the |this )?model\b)/i.test(upstreamMessage || '');
}

export async function withModelFallback(policy, attempt) {
  const { primary, fallbacks } = modelPolicy(policy);
  const candidates = [primary, ...fallbacks];
  const modelFallbacks = [];
  for (const model of candidates) {
    try {
      const result = await attempt(model);
      const { reportedModel, ...response } = result;
      return {
        ...response,
        model: reportedModel || model,
        requestedModel: primary,
        acceptedModel: model,
        modelSource: reportedModel ? 'provider' : 'accepted_request',
        modelFallbacks,
      };
    } catch (error) {
      const unavailable = explicitlyUnavailable(error);
      if (!unavailable || model === candidates.at(-1)) {
        if (error.diagnostics) {
          error.diagnostics = { ...error.diagnostics, requestedModel: primary, attemptedModel: model, modelFallbacks };
        }
        throw error;
      }
      modelFallbacks.push({
        model,
        httpStatus: error.diagnostics.httpStatus,
        upstreamCode: error.diagnostics.upstreamCode,
      });
    }
  }
}

export async function probeLocalModels(auth, fetchImpl = fetch) {
  const config = readModels();
  const policies = [config.image, config.detail, config.draft, config.legacy, ...Object.values(config.textProfiles)];
  const candidates = [...new Set(policies.filter(Boolean)
    .flatMap(({ primary, fallbacks }) => [primary, ...fallbacks]))];
  const response = await fetchImpl('https://chatgpt.com/backend-api/codex/models?client_version=0.156.1', {
    redirect: 'error',
    signal: AbortSignal.timeout(10000),
    headers: {
      Authorization: 'Bearer ' + auth.token,
      'ChatGPT-Account-ID': auth.account,
      Accept: 'application/json',
      originator: 'codex_cli_rs',
      'User-Agent': 'codex_cli_rs/0.156.1',
    },
  });
  if (!response.ok) return { state: 'unavailable', httpStatus: response.status, listed: [] };
  const payload = await response.json();
  const entries = payload.models ?? payload.data;
  if (!Array.isArray(entries)) return { state: 'unknown', httpStatus: response.status, listed: [] };
  const offered = new Set(entries.map((entry) => entry?.slug ?? entry?.id));
  return { state: 'reachable', httpStatus: response.status, listed: candidates.filter((id) => offered.has(id)) };
}
