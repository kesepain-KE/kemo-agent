import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'
import { cardHistory } from '../src/test/cardHistory.ts'

// With Chrome and Playwright installed: npm run build, then node scripts/check-chat-rendering.mjs.
// Set PLAYWRIGHT_MODULE to the package's absolute path if it is installed outside this project.
const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE || 'playwright')
const root = fileURLToPath(new URL('..', import.meta.url))
const logo = fileURLToPath(new URL('../dist/kemo-agent.jpg', import.meta.url))
const user = 'rendering-fixture'
const sessionId = 'chat-rendering'
const userPath = '/api/users/' + user
const sessionPath = userPath + '/sessions/' + sessionId
const session = { session_id: sessionId, state: 'open', run_state: 'idle', title: '网页渲染验收', integration_count: 2 }
const fence = (widget) => '```kemo-widget\n' + JSON.stringify(widget) + '\n```'
const tableWidget = fence({
  schema_version: 1, id: 'grouped-table', component: 'data-table',
  fallback_text: '季度明细见表。',
  props: {
    title: '季度明细',
    columns: [
      { key: 'name', label: '项目' }, { key: 'region', label: '地区' },
      { key: 'q1', label: '一季度', group: '上半年' }, { key: 'q2', label: '二季度', group: '上半年' },
    ],
    rows: [
      ['项目 A', '华东', 10, 3],
      ['项目 B', '华北', 2, 9],
      ...Array.from({ length: 22 }, (_, i) => [
        '项目 ' + (i + 3) + '·订单与库存明细'.repeat(8), '区域汇总与渠道分类'.repeat(8),
        '一季度指标附注'.repeat(8), '二季度指标附注'.repeat(8),
      ]),
    ],
    page_size: 24,
  },
})
const graphWidget = fence({
  schema_version: 1, id: 'function-plot', component: 'interactive-visual',
  props: { kind: 'function', coefficients: [1, 0, 0], x_range: [-4, 4] },
})
const history = cardHistory({
  user, session_id: sessionId,
  messages: [
    { role: 'user', content: '查看计算说明' },
    { role: 'assistant', content: ['**函数曲线**。第一条[^1]：$y=x^2$。', '$$\n\\sum_{i=1}^3 i = 6\n$$', graphWidget, '[^1]: 第一个来源'].join('\n\n') },
    { role: 'user', content: '查看季度明细' },
    { role: 'assistant', content: '正在核对季度数据。', level: 'interim' },
    { role: 'assistant', content: ['第二条[^1]。', tableWidget, '[^1]: 第二个来源'].join('\n\n') },
  ],
  integrations: [1, 2].map(integration_number => ({ integration_number, response_closed: true, status: 'completed' })),
})

const fixtures = {
  'GET /api/auth/status': {
    enabled: false, authenticated: true, stage: 'none', requires_both: false,
    methods: { token: false, password: false }, session_cookie_configured: false,
  },
  'GET /api/health': { status: 'ok', service: 'kemo-agent-web', version: 1 },
  'GET /api/version': { name: 'kemo-agent', version: '2.2.0', schema_version: 1, compatibility: {}, components: [], read_only: true },
  'GET /api/users': { users: [{ name: user }] },
  ['GET ' + userPath + '/sessions']: { user, source: 'web', sessions: [session] },
  ['GET ' + userPath + '/preferences']: { user, appearance: { theme: 'light', font_size: 'medium', language: 'zh-CN' } },
  ['GET ' + userPath + '/overview']: {
    user, session_id: sessionId, context: { usage: {}, limit: 384000, percent: 0, integration_count: 2 },
    provider: { type: 'chat', model: '', configured: false },
    counts: { sessions: 1, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 0 },
    agents: [], activities: [], active_plan: null,
  },
  ['GET ' + userPath + '/background/status']: { user, available: false, settings: { enabled: false } },
  ['GET ' + userPath + '/runtime/status']: {
    user, schema_version: 1, included_sections: ['tokens'],
    api: { type: 'chat', model: '', configured: false },
    context: { percent: 0, used_tokens: 0, max_tokens: 384000 },
    tokens: {
      date: '2026-12-11', timezone: 'Asia/Shanghai', sent_tokens: 0, received_tokens: 0,
      total_tokens: 0, cached_tokens: 0, cache_rate: 0, request_count: 0, estimated: false, trend: [],
    },
    prompt: { content: '', total_chars: 0, estimated_tokens: 0, components: [] },
    message_routes: { summary: { connected_transports: 0, total_transports: 0 }, routes: [] },
    system_cron: { tracking: 'execution_log', tasks: [], executions: [] },
    congestion: {
      provider: { active_requests: 0, max_requests: 1, available_requests: 1, waiting_estimate: 0 },
      web: { active_chats: 0, max_chats: 1, pending_chats: 0, max_pending: 1 },
      message_router: { active_workers: 0, max_workers: 1, queued_messages: 0, max_queued: 1 },
    },
  },
  ['GET ' + userPath + '/tasks']: {
    user, summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 },
    plans: [], cron_tasks: [], executions: [],
  },
  ['POST ' + sessionPath + '/lease']: { user, source: 'web', session_id: sessionId, leased: true, active_clients: 1 },
  ['POST ' + sessionPath + '/lease/release']: { user, source: 'web', session_id: sessionId, released: true, active_clients: 0 },
  ['GET ' + sessionPath + '/history']: history,
  ['GET ' + sessionPath + '/run']: { run: null },
  ['GET ' + sessionPath + '/todo']: { board: null },
  ['GET ' + sessionPath + '/decisions']: { user, source: 'web', session_id: sessionId, enabled: false, revision: 0, decisions: [] },
}

async function checkFootnotes(page, replies) {
  const ids = []
  for (const [i, source] of ['第一个来源', '第二个来源'].entries()) {
    const reply = replies.nth(i)
    const ref = reply.locator('a[data-footnote-ref]')
    const { id, hash, description, back } = await ref.evaluate(link => {
      const owner = link.closest('article')
      const target = document.getElementById(link.hash.slice(1))
      const heading = document.getElementById(link.getAttribute('aria-describedby'))
      if (!owner?.contains(target) || !target.closest('[data-footnotes]')?.contains(heading)) {
        throw new Error('Footnote or its accessible description escaped the reply')
      }
      return { id: link.id, hash: link.hash, description: heading.textContent, back: target.textContent }
    })
    assert.equal(description, '脚注')
    assert.ok(back.includes(source), back)
    await ref.click()
    await page.waitForFunction(value => document.querySelector(':target')?.id === value, hash.slice(1))
    await reply.locator('a[data-footnote-backref]').click()
    await page.waitForFunction(value => document.querySelector(':target')?.id === value, id)
    ids.push(id)
  }
  assert.notEqual(...ids)
}

async function checkTable(page) {
  const scroll = page.getByRole('region', { name: '季度明细' }).getByRole('group', { name: '表格' })
  await scroll.scrollIntoViewIfNeeded()
  const headers = await scroll.locator('thead tr').evaluateAll(rows => rows.map(row =>
    Array.from(row.cells, cell => [cell.textContent.trim(), cell.rowSpan, cell.colSpan])))
  assert.deepEqual(headers, [
    [['项目', 2, 1], ['地区', 2, 1], ['上半年', 1, 2]],
    [['一季度', 1, 1], ['二季度', 1, 1]],
  ])
  const table = await scroll.evaluate(element => {
    const rows = element.querySelector('table').rows
    const cols = [rows[0].cells[0], rows[0].cells[1], ...rows[1].cells]
    const cells = [...rows[2].cells]
    const aligned = cols.every((cell, i) => (
      Math.abs(cell.getBoundingClientRect().left - cells[i].getBoundingClientRect().left) <= 1
    ))
    const head = element.querySelector('thead')
    const top = head.getBoundingClientRect().top
    element.scrollTo({ left: 120, top: 120, behavior: 'instant' })
    const chat = element.closest('.chat-scroll')
    return {
      first: cells.map(cell => cell.textContent), aligned,
      x: element.scrollLeft, y: element.scrollTop, headerShift: Math.abs(head.getBoundingClientRect().top - top),
      overflow: chat.scrollWidth - chat.clientWidth,
    }
  })
  assert.deepEqual(table.first, ['项目 A', '华东', '10', '3'])
  assert.ok(table.aligned, 'Header and data columns are misaligned')
  assert.ok(table.x > 0 && table.y > 0, 'Table did not scroll in both directions')
  assert.ok(table.headerShift <= 1, 'Table header did not stay pinned')
  assert.ok(table.overflow <= 1, 'Table overflowed the chat column')
}

async function checkGraph(reply) {
  await reply.locator('strong').filter({ hasText: /^函数曲线$/ }).waitFor()
  await reply.locator('.katex-display').waitFor()
  await reply.locator('p .katex').waitFor()
  const graph = reply.getByRole('region', { name: '函数图像' })
  const curve = graph.locator('polyline')
  const x = graph.getByRole('slider', { name: 'x', exact: true })
  await x.fill('75')
  assert.equal(await graph.getByRole('status').textContent(), 'x = 2 · y = 4')
  const points = await curve.getAttribute('points')
  await graph.getByRole('slider', { name: 'a', exact: true }).fill('2')
  assert.notEqual(await curve.getAttribute('points'), points)
  assert.equal(await graph.getByRole('status').textContent(), 'x = 2 · y = 8')
  await graph.getByRole('button', { name: '重置参数' }).click()
  assert.equal(await graph.getByRole('status').textContent(), 'x = 0 · y = 0')
}

const server = await preview({ root, configFile: false, preview: { host: '127.0.0.1', port: 0 } })
try {
  const origin = 'http://127.0.0.1:' + server.httpServer.address().port
  const browser = await chromium.launch({ channel: 'chrome' })
  try {
    const page = await browser.newPage({ viewport: { width: 1320, height: 900 }, locale: 'zh-CN', reducedMotion: 'reduce', serviceWorkers: 'block' })
    page.setDefaultTimeout(8000)
    let clipboardText
    await page.exposeFunction('recordFixtureClipboard', text => { clipboardText = text })
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', { value: { writeText: window.recordFixtureClipboard } })
    })
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      if (!url.pathname.startsWith('/api/')) return route.continue()
      if (url.pathname === '/api/logo') return route.fulfill({ path: logo })
      if (url.pathname === userPath + '/avatar') return route.fulfill({ status: 204 })
      const key = request.method() + ' ' + url.pathname
      if (Object.hasOwn(fixtures, key)) return route.fulfill({ json: fixtures[key] })
      errors.push('Unexpected API call: ' + key)
      return route.fulfill({ status: 404 })
    })
    try {
      await page.goto(origin + '/chat?' + new URLSearchParams({ user, session: sessionId }))
      const replies = page.locator('article.msg.is-assistant')
      await replies.nth(1).waitFor()
      await checkFootnotes(page, replies)
      await checkTable(page)
      await checkGraph(replies.first())
      const reply = replies.nth(1)
      await reply.getByRole('button', { name: '展开处理过程' }).click()
      await reply.getByText('正在核对季度数据。').waitFor()
      const copy = reply.getByRole('button', { name: '复制智能体回复' })
      await copy.click()
      await copy.getByText('已复制').waitFor()
      assert.equal(clipboardText, '第二条[^1]。\n\n季度明细见表。\n\n[^1]: 第二个来源')
      assert.deepEqual(errors, [])
    } catch (error) {
      if (errors.length) console.error(errors.join('\n'))
      throw error
    }
  } finally {
    await browser.close()
  }
} finally {
  await server.close()
}
console.log('Chat checks passed in Chrome: rendering, table scrolling, interactive plot and final-only reply copy.')
