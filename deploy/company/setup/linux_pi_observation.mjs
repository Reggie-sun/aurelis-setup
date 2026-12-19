import { linkSync, unlinkSync, writeFileSync } from 'node:fs'

export default function observeOneTurn(pi) {
  const file = process.env.AURELIS_OBS_RESULT
  const model = process.env.AURELIS_OBS_MODEL
  const provider = process.env.AURELIS_OBS_PROVIDER
  const target = process.env.AURELIS_OBS_TARGET
  const header = process.env.AURELIS_OBS_HEADER
  const deadline = Number(process.env.AURELIS_OBS_DEADLINE)
  if (!file || !model || !provider || !target || !header || !Number.isSafeInteger(deadline)) return
  const endpoints = {
    'openai-completions': '/chat/completions',
    'openai-responses': '/responses',
  }
  const requestTarget = ctx => {
    const endpoint = endpoints[ctx.model?.api]
    return endpoint && ctx.model?.baseUrl?.replace(/\/$/, '') + endpoint
  }

  let responses = 0
  let requests = 0
  let responseId
  let complete = false
  let submitted = false
  let closed = false

  const sameModel = ctx =>
    ctx.model?.id === model && ctx.model?.provider === provider &&
    requestTarget(ctx) === target

  pi.on('session_before_switch', () => { closed = true })
  pi.on('session_before_fork', () => { closed = true })
  pi.on('before_provider_request', () => { requests++ })
  pi.on('after_provider_response', (event, ctx) => {
    responses++
    if (closed || !sameModel(ctx) || event.status !== 200) return
    const id = event.headers[header]
    if (typeof id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/.test(id)) {
      responseId = id
    }
  })
  pi.on('message_end', (event, ctx) => {
    const message = event.message
    if (message.role === 'user') submitted = true
    if (message.role !== 'assistant') return
    complete = sameModel(ctx) && message.stopReason === 'stop' &&
      message.content.some(part => part.type === 'text' && typeof part.text === 'string' && part.text.trim().length > 0)
  })
  pi.on('agent_settled', (event, ctx) => {
    if (closed) return
    closed = true
    const finished = Math.floor(Date.now() / 1000)
    if (event.aborted || !submitted || requests !== 1 || responses !== 1 ||
        !responseId || !complete || !sameModel(ctx) || finished > deadline) return
    const pending = file + '.pending'
    try {
      writeFileSync(pending, JSON.stringify({
        request_id: responseId, model: ctx.model.id, target: requestTarget(ctx), finished,
      }), { flag: 'wx', mode: 0o600 })
      linkSync(pending, file)
    } catch {
      // A stopped capture or an existing receipt must stay unverified.
    } finally {
      try { unlinkSync(pending) } catch {}
    }
  })
}
