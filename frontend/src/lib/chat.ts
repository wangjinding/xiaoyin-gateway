// M2: 对话 Playground —— 流式 / 非流式调用网关 /v1/chat/completions。
// 同源请求，带会话 Bearer；流式用 fetch + body reader 直接解析 SSE。

import { getToken } from '../api'

export interface Meta {
  served: string
  provider: string
  requested: string
}

export interface Usage {
  prompt_tokens?: number
  completion_tokens?: number
  total_tokens?: number
}

export interface ChatMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  images?: string[]             // 第十一轮 #3：随该条用户消息附带的图片（URL 或 data URI）
  imgNames?: string[]           // 第十三轮：图片文件名（展示用，data URI 看不出来源）
  imgThumbs?: string[]          // 第十三轮：缩略图 data URI —— 落服务端历史时用它替代原图
                                //   （服务端单条 512KB，原图 base64 会被截断成坏图）
  reasoning?: string          // 推理内容（reasoning_content），单独折叠展示
  meta?: Meta                  // 网关元信息（served/provider）
  usage?: Usage
  cost?: number                // estimated_cost_cny（仅非流式）
  streaming?: boolean           // 正在流式输出中
  error?: string
}

let idSeq = 1
export function nextId(): number { return idSeq++ }
export function seekId(maxId: number): void { idSeq = maxId + 1 }

export interface HistItem {
  role: string
  content: string
  images?: string[]
}

/** 组装给网关的 messages（system 前缀 + 历史 user/assistant 正文；推理不随历史发送）。
 *  带 images 的用户消息会发成 OpenAI 视觉格式：content=[{type:text},{type:image_url,...}]。 */
export function buildPayloadMessages(
  system: string,
  history: HistItem[],
): { role: string; content: any }[] {
  const out: { role: string; content: any }[] = []
  if (system && system.trim()) out.push({ role: 'system', content: system })
  for (const m of history) {
    const imgs = (m.images || []).filter(Boolean)
    if (!m.content && !imgs.length) continue
    if (imgs.length) {
      const parts: any[] = []
      if (m.content) parts.push({ type: 'text', text: m.content })
      for (const url of imgs) parts.push({ type: 'image_url', image_url: { url } })
      out.push({ role: m.role, content: parts })
    } else {
      out.push({ role: m.role, content: m.content })
    }
  }
  return out
}

/** 分块解析 SSE，回调每个 data 事件。返回被 [DONE] 或流结束决定的结果。 */
export async function streamChat(
  payload: Record<string, any>,
  onChunk: (chunk: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch('/v1/chat/completions', {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
    signal,
  })
  if (!resp.ok) {
    let body: any = null
    try { body = await resp.json() } catch { /* 不是 JSON */ }
    const err: any = new Error((body && (body.detail?.message || body.detail)) || `HTTP ${resp.status}`)
    err.status = resp.status
    err.body = body
    throw err
  }
  if (!resp.body) return
  const reader = resp.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    let idx
    while ((idx = buf.indexOf('\n\n')) !== -1) {
      const frame = buf.slice(0, idx)
      buf = buf.slice(idx + 2)
      for (const line of frame.split('\n')) {
        if (!line.startsWith('data: ')) continue
        const data = line.slice(6)
        if (data.trim() === '[DONE]') return
        let chunk: any
        try { chunk = JSON.parse(data) } catch { continue }
        onChunk(chunk)
      }
    }
  }
}

/** 非流式：直接拿完整对象。 */
export async function chatOnce(payload: Record<string, any>): Promise<any> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch('/v1/chat/completions', {
    method: 'POST',
    headers,
    body: JSON.stringify(payload),
  })
  let body: any = null
  try { body = await resp.json() } catch { /* 忽略 */ }
  if (!resp.ok) {
    const err: any = new Error((body && (body.detail?.message || body.detail)) || `HTTP ${resp.status}`)
    err.status = resp.status
    err.body = body
    throw err
  }
  return body
}
// ══════════════════════════════════════════════════════════════════
// 2026-12-07：按模型协议线适配（老板要求）
//   —— 网关坚持「不转格式」，但对话页可以自己选对端点：
//   · chat/completions 模型 → /v1/chat/completions（原逻辑）
//   · responses 模型       → /v1/responses（muse-spark / gpt-6-luna / grok-4.7 等）
//   · messages 模型        → /v1/messages（claude-haiku / qwen4-max）
//   对外统一输出 **OpenAI chat 形状**（choices[].message / delta），
//   这样 Chat.vue 的渲染逻辑一行都不用改。
// ══════════════════════════════════════════════════════════════════

export type Protocol = 'chat/completions' | 'responses' | 'messages'

const ENDPOINT: Record<Protocol, string> = {
  'chat/completions': '/v1/chat/completions',
  responses: '/v1/responses',
  messages: '/v1/messages',
}

/** 从模型的能力声明里挑一条对话页能用的线（优先级 chat → responses → messages）。 */
export function pickProtocol(protocols: string[] | undefined): Protocol {
  const list = protocols || []
  for (const p of ['chat/completions', 'responses', 'messages'] as Protocol[]) {
    if (list.includes(p)) return p
  }
  return 'chat/completions'
}

function textOf(content: any): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content.map((c) => (c && (c.text || c.content)) || '').join('')
  }
  return ''
}

/** chat 形状的 messages → 目标协议线的请求体。 */
function buildBody(payload: Record<string, any>, protocol: Protocol): Record<string, any> {
  if (protocol === 'chat/completions') return payload

  const msgs: any[] = payload.messages || []
  const system = msgs.filter((m) => m.role === 'system').map((m) => textOf(m.content)).join('\n')
  const rest = msgs.filter((m) => m.role !== 'system')

  if (protocol === 'responses') {
    const input: any[] = []
    for (const m of rest) {
      // ⚠ 内容块类型按角色区分（2026-12-07 实测报错修正）：
      //   Responses API 里 user/system 消息用 input_text，**assistant 历史必须用 output_text**
      //   —— 全写成 input_text 会被上游拒绝：content type 'input_text' is not valid on
      //   'assistant' messages（多轮对话第一轮就 400）。
      const textType = m.role === 'assistant' ? 'output_text' : 'input_text'
      if (Array.isArray(m.content)) {
        // 带图：只可能出现在 user 消息上 → input_image
        const parts: any[] = []
        for (const c of m.content) {
          if (c && c.type === 'text') parts.push({ type: textType, text: c.text || '' })
          else if (c && c.type === 'image_url') parts.push({ type: 'input_image', image_url: c.image_url?.url || c.image_url })
        }
        input.push({ type: 'message', role: m.role, content: parts })
      } else {
        input.push({ type: 'message', role: m.role, content: [{ type: textType, text: String(m.content ?? '') }] })
      }
    }
    const body: Record<string, any> = {
      model: payload.model,
      input,
      stream: !!payload.stream,
    }
    if (system) body.instructions = system
    if (payload.max_tokens != null) body.max_output_tokens = payload.max_tokens
    if (payload.temperature != null) body.temperature = payload.temperature
    if (payload.top_p != null) body.top_p = payload.top_p
    return body
  }

  // messages（Anthropic 形状）
  const body: Record<string, any> = {
    model: payload.model,
    messages: rest.map((m) => ({ role: m.role, content: m.content })),
    max_tokens: payload.max_tokens ?? 4096,
    stream: !!payload.stream,
  }
  if (system) body.system = system
  if (payload.temperature != null) body.temperature = payload.temperature
  if (payload.top_p != null) body.top_p = payload.top_p
  return body
}

/** responses 响应体 → OpenAI chat 形状。 */
function fromResponses(r: any): any {
  let content = ''
  let reasoning = ''
  for (const item of r.output || []) {
    if (item.type === 'reasoning') {
      if (Array.isArray(item.summary)) reasoning += item.summary.map((s: any) => s.text || '').join('')
      if (Array.isArray(item.content)) reasoning += item.content.map((s: any) => s.text || '').join('')
    } else if (item.type === 'message') {
      for (const c of item.content || []) {
        if (c.type === 'output_text' || c.type === 'text') content += c.text || ''
      }
    }
  }
  if (r.error && !content) throw new Error(r.error.message || 'responses call failed')
  return {
    id: r.id, object: 'chat.completion', model: r.model,
    choices: [{
      index: 0,
      message: { role: 'assistant', content, ...(reasoning ? { reasoning_content: reasoning } : {}) },
      finish_reason: r.status === 'incomplete' ? 'length' : 'stop',
    }],
    usage: {
      prompt_tokens: r.usage?.input_tokens ?? 0,
      completion_tokens: r.usage?.output_tokens ?? 0,
      total_tokens: r.usage?.total_tokens ?? 0,
    },
  }
}

/** messages 响应体 → OpenAI chat 形状。 */
function fromMessages(r: any): any {
  let content = ''
  let reasoning = ''
  for (const b of r.content || []) {
    if (b.type === 'text') content += b.text || ''
    else if (b.type === 'thinking') reasoning += b.thinking || ''
  }
  return {
    id: r.id, object: 'chat.completion', model: r.model,
    choices: [{
      index: 0,
      message: { role: 'assistant', content, ...(reasoning ? { reasoning_content: reasoning } : {}) },
      finish_reason: r.stop_reason === 'max_tokens' ? 'length' : 'stop',
    }],
    usage: {
      prompt_tokens: r.usage?.input_tokens ?? 0,
      completion_tokens: r.usage?.output_tokens ?? 0,
      total_tokens: ((r.usage?.input_tokens ?? 0) + (r.usage?.output_tokens ?? 0)),
    },
  }
}

/** 各线 SSE 事件 → 统一 chunk（OpenAI chat 形状）。返回 null 表示不产出内容。 */
function fromStreamEvent(protocol: Protocol, ev: any): any | null {
  if (protocol === 'responses') {
    if (ev.type === 'response.output_text.delta' && ev.delta) {
      return { choices: [{ index: 0, delta: { content: ev.delta } }] }
    }
    if ((ev.type === 'response.reasoning_text.delta' || ev.type === 'response.reasoning_summary_text.delta') && ev.delta) {
      return { choices: [{ index: 0, delta: { reasoning_content: ev.delta } }] }
    }
    if (ev.type === 'response.completed' || ev.type === 'response.incomplete') {
      const u = ev.response?.usage || {}
      return {
        choices: [], usage: {
          prompt_tokens: u.input_tokens ?? 0,
          completion_tokens: u.output_tokens ?? 0,
          total_tokens: u.total_tokens ?? 0,
        },
      }
    }
    if (ev.type === 'error' || ev.error) {
      return { error: (ev.error && (ev.error.message || ev.error)) || 'responses stream error' }
    }
    return null
  }

  if (protocol === 'messages') {
    if (ev.type === 'content_block_delta' && ev.delta) {
      if (ev.delta.type === 'text_delta' && ev.delta.text) {
        return { choices: [{ index: 0, delta: { content: ev.delta.text } }] }
      }
      if (ev.delta.type === 'thinking_delta' && ev.delta.thinking) {
        return { choices: [{ index: 0, delta: { reasoning_content: ev.delta.thinking } }] }
      }
      return null
    }
    if (ev.type === 'message_delta') {
      const u = ev.usage || {}
      if (!u.input_tokens && !u.output_tokens) return null
      return {
        choices: [], usage: {
          prompt_tokens: u.input_tokens ?? 0,
          completion_tokens: u.output_tokens ?? 0,
          total_tokens: (u.input_tokens ?? 0) + (u.output_tokens ?? 0),
        },
      }
    }
    if (ev.type === 'error') {
      return { error: (ev.error && (ev.error.message || ev.error)) || 'messages stream error' }
    }
    return null
  }

  return ev  // chat/completions：原样
}

/** 按协议线发请求（非流式），统一返回 chat 形状。 */
export async function chatOnceByProtocol(
  payload: Record<string, any>,
  protocol: Protocol = 'chat/completions',
): Promise<any> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch(ENDPOINT[protocol], {
    method: 'POST',
    headers,
    body: JSON.stringify(buildBody(payload, protocol)),
  })
  let body: any = null
  try { body = await resp.json() } catch { /* 忽略 */ }
  if (!resp.ok) {
    const msg = (body && (body.error?.message || body.detail?.message || body.detail || body.error)) || `HTTP ${resp.status}`
    const err: any = new Error(msg)
    err.status = resp.status
    err.body = body
    throw err
  }
  if (protocol === 'responses') return fromResponses(body)
  if (protocol === 'messages') return fromMessages(body)
  return body
}

/** 按协议线发请求（流式），回调统一为 chat chunk 形状。 */
export async function streamChatByProtocol(
  payload: Record<string, any>,
  onChunk: (chunk: any) => void,
  signal: AbortSignal | undefined,
  protocol: Protocol = 'chat/completions',
): Promise<void> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const resp = await fetch(ENDPOINT[protocol], {
    method: 'POST',
    headers,
    body: JSON.stringify(buildBody(payload, protocol)),
    signal,
  })
  if (!resp.ok) {
    let body: any = null
    try { body = await resp.json() } catch { /* 非 JSON */ }
    const msg = (body && (body.error?.message || body.detail?.message || body.detail || body.error)) || `HTTP ${resp.status}`
    const err: any = new Error(msg)
    err.status = resp.status
    err.body = body
    throw err
  }
  if (!resp.body) return
  const reader = resp.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    let idx
    while ((idx = buf.indexOf('\n\n')) !== -1) {
      const frame = buf.slice(0, idx)
      buf = buf.slice(idx + 2)
      // 一个 SSE frame 可能有多行 data:（messages/responses 都有），按规范拼接
      const datas: string[] = []
      for (const line of frame.split('\n')) {
        if (line.startsWith('data:')) datas.push(line.slice(5).trimStart())
      }
      if (!datas.length) continue
      const raw = datas.join('\n')
      if (raw.trim() === '[DONE]') return
      let ev: any
      try { ev = JSON.parse(raw) } catch { continue }
      const chunk = fromStreamEvent(protocol, ev)
      if (chunk) onChunk(chunk)
    }
  }
}
