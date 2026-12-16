import assert from 'node:assert/strict';
import test from 'node:test';
import { decodeImageResponse, generateWithLocalChatGPT, safeProviderError } from '../server/bridge/chatgpt-images.mjs';
import { generateTextWithLocalChatGPT, parseResponsesOutput, runLocalSkillTurn } from '../server/bridge/chatgpt-text.mjs';

const TINY_PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg==';

test('text-only generation hits images/generations without images field', async () => {
  let capturedUrl = '';
  let capturedBody = null;
  const fakeFetch = async (url, init) => {
    capturedUrl = url;
    capturedBody = JSON.parse(init.body);
    return new Response(JSON.stringify({ data: [{ b64_json: TINY_PNG_B64 }] }), { status: 200 });
  };
  const res = await generateWithLocalChatGPT(
    { auth: { token: 'tok', account: 'acc' }, prompt: 'Rainy bookstore portrait', references: [], size: '1024x1536' },
    fakeFetch,
  );
  assert.equal(capturedUrl, 'https://chatgpt.com/backend-api/codex/images/generations');
  assert.equal(capturedBody.size, '1024x1536');
  assert.equal('images' in capturedBody, false);
  assert.ok(res.image.startsWith('data:image/png;base64,'));
  assert.equal(res.model, capturedBody.model);
  assert.equal(res.modelSource, 'accepted_request');
});

test('image generation falls back only on an explicit model rejection and records the provider model', async () => {
  const attempted = [];
  const request = {
    auth: { token: 'tok', account: 'acc' },
    prompt: 'Bookshop',
    policy: { primary: 'fixture-primary', fallbacks: ['fixture-old'] },
  };
  const fakeFetch = async (_url, init) => {
    const { model } = JSON.parse(init.body);
    attempted.push(model);
    if (model === request.policy.primary) {
      return new Response(JSON.stringify({ error: { code: 'model_not_found' } }), { status: 404 });
    }
    return new Response(JSON.stringify({ model: 'fixture-snapshot', data: [{ b64_json: TINY_PNG_B64 }] }), { status: 200 });
  };
  const result = await generateWithLocalChatGPT(request, fakeFetch);
  assert.deepEqual(attempted, ['fixture-primary', 'fixture-old']);
  assert.equal(result.requestedModel, 'fixture-primary');
  assert.equal(result.acceptedModel, 'fixture-old');
  assert.equal(result.model, 'fixture-snapshot');
  assert.equal(result.modelSource, 'provider');
  assert.deepEqual(result.modelFallbacks, [{ model: 'fixture-primary', httpStatus: 404, upstreamCode: 'model_not_found' }]);
});

test('image generation does not resubmit on moderation, rate limit, or uncertain failures', async () => {
  const request = {
    auth: { token: 'tok', account: 'acc' },
    prompt: 'Bookshop',
    policy: { primary: 'fixture-primary', fallbacks: ['fixture-old'] },
  };
  for (const [status, code] of [[400, 'moderation_blocked'], [429, 'rate_limit'], [502, 'server_error']]) {
    const attempted = [];
    await assert.rejects(generateWithLocalChatGPT(request, async (_url, init) => {
      attempted.push(JSON.parse(init.body).model);
      return new Response(JSON.stringify({ error: { code } }), { status });
    }));
    assert.deepEqual(attempted, ['fixture-primary']);
  }
});

test('reference generation hits images/edits with images array', async () => {
  let capturedUrl = '';
  let capturedBody = null;
  const fakeFetch = async (url, init) => {
    capturedUrl = url;
    capturedBody = JSON.parse(init.body);
    return new Response(JSON.stringify({ data: [{ b64_json: TINY_PNG_B64 }] }), { status: 200 });
  };
  await generateWithLocalChatGPT(
    { auth: { token: 'tok', account: 'acc' }, prompt: 'Edit lip color', references: ['ref1', 'ref2'] },
    fakeFetch,
  );
  assert.equal(capturedUrl, 'https://chatgpt.com/backend-api/codex/images/edits');
  assert.deepEqual(
    capturedBody.images.map((x) => x.image_url),
    ['ref1', 'ref2'],
  );
});

test('generateTextWithLocalChatGPT parses SSE deltas and sends input_image when provided', async () => {
  let capturedBody = null;
  const sse = [
    'event: response.output_text.delta',
    'data: {"type":"response.output_text.delta","delta":"人物："}',
    '',
    'event: response.output_text.delta',
    'data: {"type":"response.output_text.delta","delta":"24岁女性"}',
    '',
    'data: [DONE]',
    '',
  ].join('\n');
  const fakeFetch = async (url, init) => {
    assert.equal(url, 'https://chatgpt.com/backend-api/codex/responses');
    capturedBody = JSON.parse(init.body);
    return new Response(sse, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  };
  const res = await generateTextWithLocalChatGPT(
    {
      auth: { token: 'tok', account: 'acc' },
      instructions: '十维写作',
      prompt: '生成提示词',
      images: ['data:image/png;base64,AAA='],
    },
    fakeFetch,
  );
  assert.equal(capturedBody.model, 'gpt-6.3-astra');
  assert.equal(res.requestedModel, 'gpt-6.3-astra');
  assert.equal(res.text, '人物：24岁女性');
  assert.equal(capturedBody.input[0].content[1].type, 'input_image');
  assert.equal(capturedBody.store, false);
});

test('default text requests prefer the previous Astra over Sol when unavailable', async () => {
  const request = { auth: { token: 'tok', account: 'acc' }, prompt: 'test' };
  const order = ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol'];
  for (const [index, accepted] of order.entries()) {
    const attempted = [];
    const result = await generateTextWithLocalChatGPT(request, async (_url, init) => {
      attempted.push(JSON.parse(init.body).model);
      if (attempted.length <= index) {
        return Response.json({ error: { code: 'model_not_available' } }, { status: 404 });
      }
      return Response.json({ output_text: 'ok', model: 'provider-reported' });
    });
    assert.deepEqual(attempted, order.slice(0, index + 1));
    assert.equal(result.requestedModel, order[0]);
    assert.equal(result.acceptedModel, accepted);
    assert.equal(result.model, 'provider-reported');
    assert.deepEqual(result.modelFallbacks.map(item => item.model), order.slice(0, index));
  }
});

test('rate limits do not downgrade the default text model', async () => {
  const request = { auth: { token: 'tok', account: 'acc' }, prompt: 'test' };
  const rateLimited = [];
  await assert.rejects(generateTextWithLocalChatGPT(request, async (_url, init) => {
    rateLimited.push(JSON.parse(init.body).model);
    return Response.json({ error: { code: 'rate_limit' } }, { status: 429 });
  }));
  assert.deepEqual(rateLimited, ['gpt-6.3-astra']);
});

test('parseResponsesOutput handles JSON fallback and redacts errors', () => {
  const ok = parseResponsesOutput(
    'application/json',
    JSON.stringify({ output: [{ content: [{ type: 'output_text', text: '润色结果' }] }] }),
    200,
  );
  assert.equal(ok.text, '润色结果');
  assert.throws(() => parseResponsesOutput('application/json', JSON.stringify({ error: { message: 'Bearer tok123' } }), 401, ['tok123']), /登录已失效/);
});

test('skill turn returns tool calls without requiring text, then sends the tool result', async () => {
  const call = {
    type: 'function_call', call_id: 'fixture-call', name: 'read_skill_reference',
    arguments: '{"path":"references/style.md"}',
  };
  const output = { type: 'function_call_output', call_id: call.call_id, output: '技法参考' };
  const input = [{ role: 'user', content: [{ type: 'input_text', text: '优化人像' }] }];
  const request = { auth: { token: 'test', account: 'test' }, instructions: '先读技能引用', input, tools: [] };
  const respond = (item) => new Response(
    'data: ' + JSON.stringify({ type: 'response.completed', response: { output: [item] } }) + '\n\n',
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  );
  const first = await runLocalSkillTurn(request, async () => respond(call));
  assert.deepEqual(first.items, [call]);
  assert.equal(first.text, '');
  const second = await runLocalSkillTurn({ ...request, input: [...input, call, output] }, async (_url, init) => {
    assert.deepEqual(JSON.parse(init.body).input.at(-1), output);
    return respond({ type: 'message', content: [{ type: 'output_text', text: '已优化' }] });
  });
  assert.equal(second.text, '已优化');
});

test('only a structured prompt rejection supplies a fragment attribution', () => {
  const excerpt = 'fixture phrase';
  for (const [param, detail, expected] of [
    ['prompt', { rejected_prompt_excerpt: excerpt }, excerpt],
    ['prompt', {}, undefined],
    ['image', { rejected_prompt_excerpt: excerpt }, undefined],
  ]) {
    const payload = { error: { code: 'moderation_blocked', param, message: 'safety_violations=[category]', ...detail } };
    assert.throws(() => decodeImageResponse(JSON.stringify(payload), 400), error => {
      assert.equal(error.code, 'CONTENT_REJECTED');
      assert.equal(error.diagnostics.rejectedPromptExcerpt, expected);
      return true;
    });
  }
});

test('safeProviderError redacts tokens and emails', () => {
  const err = safeProviderError(
    { error: { code: 'bad_request', message: 'Bearer secret123 user@example.com' } },
    ['secret123'],
  );
  assert.equal(err.code, 'bad_request');
  assert.equal(err.message.includes('secret123'), false);
  assert.equal(err.message.includes('user@example.com'), false);
  assert.throws(() => decodeImageResponse('not-json', 502), /未返回可用数据/);
});

test('partial text deltas cannot overwrite a completed response or imply stream success', () => {
  const parse = events => parseResponsesOutput('text/event-stream',
    events.map(evt => 'data: ' + JSON.stringify(evt)).join('\n\n'), 200);
  const delta = { type: 'response.output_text.delta', delta: '前半' };
  const completed = { type: 'response.completed', response: { output_text: '前半与后半' } };
  assert.equal(parse([delta, completed]).text, '前半与后半');
  assert.throws(() => parse([delta]), {code:'INCOMPLETE_TEXT_RESPONSE'});
  assert.throws(() => parse([delta, {type:'response.incomplete', response:{incomplete_details:{reason:'max_output_tokens'}}}]),
    {code:'INCOMPLETE_TEXT_RESPONSE'});
  for (const event of [
    {type:'response.incomplete', response:{incomplete_details:{reason:'content_filter'}}},
    {type:'response.completed', response:{output:[{content:[{type:'refusal',refusal:'declined'}]}]}},
    {type:'response.failed', response:{error:{code:'content_policy_violation'}}},
  ]) assert.throws(() => parse([delta, event]), {code:'CONTENT_REJECTED'});
  assert.throws(() => parseResponsesOutput('application/json',
    JSON.stringify({status:'incomplete',output_text:'前半'}), 200), {code:'INCOMPLETE_TEXT_RESPONSE'});
});
