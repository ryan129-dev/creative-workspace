/** Local ChatGPT bridge: credentials and image bytes never leave process memory except to ChatGPT. */
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { ALLOWED_SIZES, generateWithLocalChatGPT } from './chatgpt-images.mjs';
import { generateTextWithLocalChatGPT, runLocalSkillTurn } from './chatgpt-text.mjs';
import { probeLocalModels } from './model-config.mjs';

async function session() {
  const home = process.env.CODEX_HOME || path.join(os.homedir(), '.codex');
  let data;
  try {
    data = JSON.parse(await fs.readFile(path.join(home, 'auth.json'), 'utf8'));
  } catch {
    throw Error('未找到本机登录，请先在 Codex 中使用 ChatGPT 账号登录');
  }
  const token = data.tokens?.access_token;
  const account = data.tokens?.account_id;
  if (typeof token !== 'string' || typeof account !== 'string' || !token || !account) {
    throw Error('本机登录不可用，请先在 Codex 中使用 ChatGPT 账号登录');
  }
  try {
    const claims = JSON.parse(Buffer.from(token.split('.')[1], 'base64url').toString());
    if (claims.exp && claims.exp * 1000 < Date.now()) {
      throw Error('EXPIRED');
    }
  } catch (error) {
    if (error.message === 'EXPIRED') {
      throw Error('本机登录已过期，请在 Codex 中重新登录后再连接');
    }
  }
  return { token, account };
}

async function main() {
  let input = '';
  for await (const chunk of process.stdin) input += chunk;
  const args = JSON.parse(input);
  const auth = await session();
  if (args.action === 'connect') {
    return { connected: true };
  }
  if (args.action === 'probe_models') {
    return probeLocalModels(auth);
  }
  if (args.action === 'skill_turn') {
    if (typeof args.instructions !== 'string' || !Array.isArray(args.input) || !Array.isArray(args.tools)) {
      throw Error('本机生成参数无效');
    }
    return runLocalSkillTurn({
      auth, instructions: args.instructions, input: args.input, tools: args.tools, toolChoice: args.toolChoice,
      policy: args.modelPolicy,
    });
  }
  if (args.action === 'text') {
    if (typeof args.prompt !== 'string' || !args.prompt) {
      throw Error('本机生成参数无效');
    }
    const images = Array.isArray(args.references) ? args.references : [];
    const instructions = typeof args.instructions === 'string' ? args.instructions : '你是一位专业摄影与视觉提示词设计师。';
    return generateTextWithLocalChatGPT({ auth, instructions, prompt: args.prompt, images, policy: args.modelPolicy });
  }
  if (args.action !== 'generate' || typeof args.prompt !== 'string' || !args.prompt) {
    throw Error('本机生成参数无效');
  }
  const references = Array.isArray(args.references) ? args.references : [];
  const size = typeof args.size === 'string' && ALLOWED_SIZES.has(args.size) ? args.size : '864x1536';
  return generateWithLocalChatGPT({
    auth,
    prompt: args.prompt,
    references,
    size,
    policy: args.modelPolicy,
    profile: args.modelProfile,
  });
}

main()
  .then((result) => process.stdout.write(JSON.stringify(result)))
  .catch((error) => {
    const message =
      error.diagnostics || /^(未找到本机登录|本机登录|本机生成参数|本机模型配置|ChatGPT )/.test(error.message)
        ? error.message
        : '连接中断，执行结果待核对，请勿直接重复提交';
    process.stdout.write(
      JSON.stringify({
        error: message,
        outcome:
          /^(未找到本机登录|本机登录|本机生成参数)/.test(error.message) ||
          (error.diagnostics && error.diagnostics.httpStatus >= 400 && error.diagnostics.httpStatus < 500)
            ? 'failed'
            : 'unknown',
        ...(error.code ? { errorCode: error.code } : {}),
        ...(error.diagnostics ? { diagnostics: error.diagnostics } : {}),
      }),
    );
    process.exitCode = 1;
  });
