import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { AppShell } from '../components/AppShell'
import { ProfilePage } from './ProfilePage'
import { SettingsPage } from './SettingsPage'
import { server } from '../test/server'

const pages = [
  { path: 'profile', element: <ProfilePage /> },
  { path: 'settings', element: <SettingsPage /> },
]

function renderPage(path: string, tab?: string) {
  const params = new URLSearchParams({ user: 'kesepain', session: 's1' })
  if (tab) params.set('tab', tab)
  const router = createMemoryRouter([{ path: '/', element: <AppShell />, children: pages }], { initialEntries: [`/${path}?${params}`] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
}

describe('current settings and profile pages', () => {
  it('配置搜索从只读页面按键名跨栏定位，支持键盘和鼠标，不执行搜索到的操作', async () => {
    renderPage('settings', 'about')
    const search = await screen.findByRole('combobox', { name: '搜索全部配置' })
    const query = (value: string) => fireEvent.change(search, { target: { value } })
    query('web.sensitive_input_check')
    expect(screen.getByRole('option')).toHaveTextContent('敏感信息检查')
    expect(screen.getByRole('heading', { name: '关于 Kemo' })).toBeInTheDocument()
    fireEvent.keyDown(search, { key: 'Enter', isComposing: true })
    expect(screen.getByRole('listbox')).toBeVisible()
    fireEvent.keyDown(search, { key: 'Enter' })
    const toggle = await screen.findByRole('switch', { name: '敏感信息检查' })
    expect(toggle).not.toBeChecked()
    await waitFor(() => expect(toggle.closest('.setting-row')?.className).toContain('located'))
    fireEvent.click(toggle)
    expect(search).toHaveValue('')
    query('运行限制 超时')
    const options = within(screen.getByRole('listbox')).getAllByRole('option')
    expect(options.length).toBeGreaterThan(1)
    fireEvent.keyDown(search, { key: 'ArrowDown' })
    expect(options[1]).toHaveAttribute('aria-selected', 'true')
    fireEvent.keyDown(search, { key: 'Escape' })
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    query('重启智能体')
    fireEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /重启智能体/ }))
    expect(screen.getByRole('button', { name: '重启智能体' }).closest('article')?.className).toContain('located')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '高级配置' }))
    expect(screen.getByRole('switch', { name: '敏感信息检查' })).toBeChecked()
  })

  it('输入搜索词不切换栏目、不检索用户实际配置值，清除搜索保留表单草稿', async () => {
    renderPage('settings', 'runtime')
    const value = await screen.findByRole('spinbutton', { name: '工具调用超时' })
    fireEvent.change(value, { target: { value: '4371' } })
    const search = screen.getByRole('combobox', { name: '搜索全部配置' })
    fireEvent.change(search, { target: { value: '4371' } })
    expect(screen.getByText('没有匹配的配置项')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '清除搜索' }))
    expect(search).toHaveValue('')
    fireEvent.change(search, { target: { value: 'token上限' } })
    fireEvent.click(screen.getByRole('option', { name: /Token 上限/ }))
    expect(screen.getByRole('spinbutton', { name: 'Token 上限' }).closest('.setting-row')?.className).toContain('located')
    fireEvent.click(screen.getByRole('button', { name: '运行限制' }))
    expect(screen.getByRole('spinbutton', { name: '工具调用超时' })).toHaveValue(4371)
  })

  it('主题页只提供高级白/高级黑，切换立即生效并保存兼容的 light/dark 值', async () => {
    const saves: unknown[] = []
    server.use(http.patch('/api/users/kesepain/preferences', async ({ request }) => {
      const appearance = await request.json()
      saves.push(appearance)
      return HttpResponse.json({ user: 'kesepain', appearance })
    }))
    renderPage('settings')
    const group = await screen.findByRole('radiogroup', { name: '界面主题' })
    expect(within(group).getAllByRole('radio')).toHaveLength(2)
    const white = within(group).getByRole('radio', { name: '高级白' })
    const black = within(group).getByRole('radio', { name: '高级黑' })
    await waitFor(() => expect(white).toHaveAttribute('aria-checked', 'true'))
    fireEvent.click(black)
    await waitFor(() => expect(saves).toEqual([{ theme: 'dark' }]))
    expect(black).toHaveAttribute('aria-checked', 'true')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(localStorage.getItem('kemo-theme')).toBe('dark')
    fireEvent.click(white)
    await waitFor(() => expect(saves).toEqual([{ theme: 'dark' }, { theme: 'light' }]))
    expect(white).toHaveAttribute('aria-checked', 'true')
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('记忆与上下文页读取并保存 CardStream Token 预算', async () => {
    let savedChanges: Record<string, unknown> | undefined
    server.use(
      http.get('/api/global-config', () => HttpResponse.json({
        scope: 'global',
        config: {
          agents: {
            token_limit: 1000000,
            token_compression_ratio: 0.3,
            output_reserve: 8192,
          },
          memory: { temporary_injection_limits: { seven_days: 100, one_month: 200, half_year: 300 } },
        },
        redacted_paths: [],
      })),
      http.patch('/api/global-config', async ({ request }) => {
        const body = await request.json() as { changes: Record<string, unknown> }
        savedChanges = body.changes
        return HttpResponse.json({
          scope: 'global',
          config: {
            agents: body.changes.agents,
            memory: { temporary_injection_limits: { seven_days: 100, one_month: 200, half_year: 300 } },
          },
          redacted_paths: [],
          updated: true,
        })
      }),
    )
    renderPage('settings')
    fireEvent.click(await screen.findByRole('button', { name: '记忆与上下文' }))
    const ratio = await screen.findByRole('slider', { name: '历史压缩比例' })
    expect(ratio).toHaveValue('0.3')
    const cap = screen.getByRole('spinbutton', { name: '活跃上下文软上限' })
    expect(cap).toHaveValue(384_000)
    fireEvent.change(cap, { target: { value: '2500' } })
    fireEvent.change(ratio, { target: { value: '0.4' } })
    fireEvent.click(screen.getByRole('button', { name: '保存记忆与上下文' }))
    await waitFor(() => expect(savedChanges).toMatchObject({
      agents: expect.objectContaining({
        token_limit: 1000000,
        max_active_context_tokens: 2500,
        token_compression_ratio: 0.4,
        output_reserve: 8192,
      }),
    }))
    expect(await screen.findByText('记忆与上下文 已保存')).toBeInTheDocument()
    expect(ratio).toHaveValue('0.4')
    expect(cap).toHaveValue(2500)
  })

  it('结束音效设置只在 Windows 桌面端显示且支持上传和清除', async () => {
    const userAgent = vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    let uploaded = false
    let deleted = false
    let uploadRequests = 0
    server.use(
      http.get('/api/users/kesepain/completion-sound/status', () => HttpResponse.json({
        user: 'kesepain', enabled: uploaded && !deleted, available: uploaded && !deleted,
        filename: uploaded && !deleted ? 'completion_sound.mp3' : '', mime_type: uploaded && !deleted ? 'audio/mpeg' : '',
        size: uploaded && !deleted ? 16 : 0, updated_at: uploaded && !deleted ? '2026-08-22T08:00:00Z' : '',
      })),
      http.get('/api/users/kesepain/failure-sound/status', () => HttpResponse.json({
        user: 'kesepain', enabled: false, available: false, filename: '', mime_type: '', size: 0, updated_at: '',
      })),
      http.post('/api/users/kesepain/completion-sound', () => {
        uploadRequests += 1
        uploaded = true
        deleted = false
        return HttpResponse.json({
          ok: true,
          status: { user: 'kesepain', enabled: true, available: true, filename: 'completion_sound.mp3', mime_type: 'audio/mpeg', size: 16, updated_at: '2026-08-22T08:00:00Z' },
        })
      }),
      http.delete('/api/users/kesepain/completion-sound', () => {
        deleted = true
        return HttpResponse.json({ ok: true, deleted: true })
      }),
    )

    renderPage('settings')
    expect(await screen.findByText('运行结束音效')).toBeInTheDocument()
    const failure = within(screen.getByText('运行失败音效').closest('article')!)
    expect(failure.getByRole('button', { name: '上传音效' }).querySelector('.ki-ul-arrow')).toBeInTheDocument()
    expect(failure.getByRole('button', { name: '试听' })).toBeDisabled()
    expect(failure.getByRole('button', { name: '清除' })).toBeDisabled()
    expect(screen.getByText('支持 Windows 桌面网页端；格式：MP3、WAV、Ogg、WebM；运行成功完成或受限结束时自动播放。')).toBeInTheDocument()
    expect(screen.queryByText('播放规则')).not.toBeInTheDocument()
    expect(screen.getAllByText('未设置')).toHaveLength(2)
    fireEvent.change(screen.getByLabelText('选择结束音效文件'), {
      target: { files: [new File(['ID3audio'], 'done.mp3', { type: 'audio/mpeg' })] },
    })
    expect(await screen.findByText('结束音效已保存。')).toBeInTheDocument()
    expect(uploadRequests).toBe(1)
    expect(screen.getByText(/completion_sound\.mp3/)).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: '试听' })[0]).toBeEnabled()
    fireEvent.click(screen.getAllByRole('button', { name: '清除' })[0])
    expect(await screen.findByText('结束音效已清除。')).toBeInTheDocument()
    userAgent.mockRestore()
  })

  it('手机端隐藏结束音效入口且不请求状态 API', async () => {
    const userAgent = vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Linux; Android 15; Mobile)')
    let statusRequests = 0
    server.use(http.get('/api/users/kesepain/completion-sound/status', () => {
      statusRequests += 1
      return HttpResponse.json({ user: 'kesepain', enabled: false, available: false, filename: '', mime_type: '', size: 0, updated_at: '' })
    }))
    renderPage('settings')
    expect(await screen.findByText('界面主题')).toBeInTheDocument()
    expect(screen.queryByText('运行结束音效')).not.toBeInTheDocument()
    expect(statusRequests).toBe(0)
    userAgent.mockRestore()
  })

  it('配置页保留原有八个栏目，并在末尾追加三个只读栏目', async () => {
    let savedChanges: Record<string, unknown> | undefined
    let modelDiscoveryCalls = 0
    server.use(http.patch('/api/users/kesepain/config', async ({ request }) => {
      const body = await request.json() as { changes: Record<string, unknown> }
      savedChanges = body.changes
      return HttpResponse.json({ user: 'kesepain', config: {
        ...body.changes,
        provider: { type: 'kemo', base_url: 'http://127.0.0.1:8741', api_key: '***', ...body.changes.provider as object },
      }, redacted_paths: ['provider.api_key'], updated: true })
    }), http.get('/api/users/kesepain/provider/models', () => {
      modelDiscoveryCalls += 1
      return HttpResponse.json({
        user: 'kesepain', protocol: 'kemo', api_valid: true, count: 5,
        data: [...['a', 'b', 'c', 'd'].map(id => ({ id, provider_id: 'example', provider_model: id, task: 'llm' })),
          { id: 'deepseek-deepseek-v4-flash', object: 'kemo.model', provider_id: 'deepseek', provider_model: 'deepseek-v4-flash', task: 'llm', capabilities_available: true, capabilities_url: '/model/models/deepseek-deepseek-v4-flash/capabilities' }],
      })
    }))
    renderPage('settings')
    expect(await screen.findByRole('heading', { name: '配置' })).toBeInTheDocument()
    const nav = within(screen.getByRole('navigation', { name: '配置分类' }))
    expect(nav.getAllByRole('button').map(button => button.textContent?.trim())).toEqual([
      '外观与主题', '模型与 Provider', '用户切换', '记忆与上下文', '权限边界', '运行限制',
      '高级配置', '版本查看', '关于 Kemo', '开源许可', '开发者介绍',
    ])
    expect(nav.getByRole('button', { name: '运行限制' }).querySelector('.ki-anim-sliders')).toBeInTheDocument()
    expect(nav.getByRole('button', { name: '高级配置' }).querySelector('.ki-anim-wrench')).toBeInTheDocument()
    const about = nav.getByRole('button', { name: '关于 Kemo' })
    expect(about.querySelector('.ki-anim-info .ki-info-ring')).toBeInTheDocument()
    expect(about.querySelector('.ki-anim-info .ki-info-dot')).toBeInTheDocument()
    expect(screen.queryByText('结构化配置与敏感字段保护')).not.toBeInTheDocument()
    expect(screen.getByText('界面主题')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: '小' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: '中' })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: '大' })).toBeInTheDocument()
    expect(screen.queryByText('Prompt 与 Expand')).not.toBeInTheDocument()
    expect(screen.queryByText('配置文件 JSON')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '模型与 Provider' }))
    expect(await screen.findByText('Kemo API 已验证，已获取 5 个可用模型')).toBeInTheDocument()
    expect(modelDiscoveryCalls).toBe(1)
    expect(screen.getByRole('button', { name: '主模型选择模型' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '外观与主题' }))
    expect(screen.queryByText('Kemo API 已验证，已获取 5 个可用模型')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '模型与 Provider' }))
    expect(screen.getByText('Kemo API 已验证，已获取 5 个可用模型')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '主模型选择模型' })).toBeInTheDocument()
    expect(modelDiscoveryCalls).toBe(1)
    const providerSelect = await screen.findByRole('combobox', { name: 'Provider 类型' })
    expect(providerSelect).toHaveTextContent('kemo')
    expect(providerSelect).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(providerSelect)
    expect(screen.getByRole('listbox', { name: 'Provider 类型选项' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: /chat/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('option', { name: /kemo/ }))
    expect(screen.getByLabelText('模型')).toHaveValue('test-model')
    expect(screen.getByLabelText('Base URL')).toHaveValue('http://127.0.0.1:8741')
    expect(screen.getByLabelText('API Key')).toHaveAttribute('type', 'password')
    expect(screen.getByRole('switch', { name: '流式输出' })).toHaveAttribute('aria-checked', 'false')
    expect(screen.getByRole('switch', { name: '流式输出' })).toHaveTextContent('已关闭')
    expect(screen.getByRole('combobox', { name: '思考强度' })).toHaveTextContent('中 — 均衡（推荐）')
    expect(screen.getByRole('switch', { name: '主模型支持图片输入' })).toHaveAttribute('aria-checked', 'false')
    const visionRoutingSelect = screen.getByRole('combobox', { name: '图片路由' })
    expect(visionRoutingSelect).toHaveTextContent('自动 — 主模型优先')
    expect(visionRoutingSelect).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(visionRoutingSelect)
    expect(screen.getByRole('listbox', { name: '图片路由选项' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: /仅专用视觉模型/ })).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('listbox', { name: '图片路由选项' })).not.toBeInTheDocument()
    expect(screen.getByLabelText('默认子智能体模型')).toHaveValue('agent-default')
    expect(screen.getByLabelText('轻量子智能体模型')).toHaveValue('summary-model')
    expect(screen.getByLabelText('推理子智能体模型')).toHaveValue('agent-reasoning')
    expect(screen.getByText('普通用户子智能体和未指定档位的后台代理；留空时继承主对话模型')).toBeInTheDocument()
    expect(screen.getByText('历史标题和记忆提取等轻量后台任务；留空时继承主对话模型')).toBeInTheDocument()
    expect(screen.getByText('任务计划、自我改进和需要较深分析的后台任务；留空时继承主对话模型')).toBeInTheDocument()
    expect(screen.getByLabelText('图片识别')).toHaveValue('vision-model')
    expect(screen.getByLabelText('文件理解')).toHaveValue('document-model')
    fireEvent.click(screen.getByRole('combobox', { name: '思考强度' }))
    fireEvent.click(screen.getByRole('option', { name: /高.*深度推理/ }))
    fireEvent.change(screen.getByLabelText('模型'), { target: { value: 'next-model' } })
    fireEvent.change(screen.getByLabelText('轻量子智能体模型'), { target: { value: 'summary-model-next' } })
    fireEvent.change(screen.getByLabelText('文件理解'), { target: { value: 'document-model-next' } })
    fireEvent.click(screen.getByRole('switch', { name: '主模型支持图片输入' }))
    fireEvent.keyDown(visionRoutingSelect, { key: 'ArrowDown' })
    fireEvent.click(screen.getByRole('option', { name: /仅专用视觉模型/ }))
    expect(visionRoutingSelect).toHaveTextContent('仅专用视觉模型')
    fireEvent.click(screen.getByRole('button', { name: '保存模型与 Provider' }))
    expect(await screen.findByText('模型与 Provider 已保存')).toBeInTheDocument()
    expect(await screen.findByText('Kemo API 已验证，已获取 5 个可用模型')).toBeInTheDocument()
    expect(modelDiscoveryCalls).toBe(1)
    expect(screen.queryByText('可选择')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '主模型选择模型' })).toHaveTextContent('选择模型')
    fireEvent.click(screen.getByRole('button', { name: '主模型选择模型' }))
    expect(screen.getByRole('listbox', { name: '主模型选项' })).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox', { name: '主模型筛选' }), { target: { value: 'deepseek-v4' } })
    expect(screen.getByRole('textbox', { name: '主模型筛选' })).toHaveValue('deepseek-v4')
    expect(within(screen.getByRole('listbox', { name: '主模型选项' })).getAllByRole('option')).toHaveLength(1)
    fireEvent.click(screen.getByRole('option', { name: /deepseek-deepseek-v4-flash/ }))
    expect(screen.getByLabelText('模型')).toHaveValue('deepseek-deepseek-v4-flash')
    fireEvent.click(screen.getByRole('button', { name: '默认子智能体模型选择模型' }))
    fireEvent.click(screen.getByRole('option', { name: /deepseek-deepseek-v4-flash/ }))
    expect(screen.getByLabelText('默认子智能体模型')).toHaveValue('deepseek-deepseek-v4-flash')
    fireEvent.click(screen.getByRole('button', { name: '图片识别选择模型' }))
    fireEvent.click(screen.getByRole('option', { name: /deepseek-deepseek-v4-flash/ }))
    expect(screen.getByLabelText('图片识别')).toHaveValue('deepseek-deepseek-v4-flash')
    await waitFor(() => expect(savedChanges).toMatchObject({
      provider: { reasoning_effort: 'high', input_modalities: ['text', 'image'] },
      agent_models: { default: 'agent-default', cheap: 'summary-model-next', reasoning: 'agent-reasoning' },
      multimodal_routing: { vision: 'dedicated' },
      multimodal_models: { file_understanding: 'document-model-next' },
    }))
    expect(savedChanges?.provider).not.toHaveProperty('base_url')
    expect(savedChanges?.provider).not.toHaveProperty('type')

    fireEvent.click(screen.getByRole('button', { name: '用户切换' }))
    expect(screen.queryByRole('combobox', { name: '可切换用户' })).not.toBeInTheDocument()
    expect(await screen.findByRole('button', { name: '切换到用户 reviewer' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: '记忆与上下文' }))
    expect(await screen.findByLabelText('Token 上限')).toHaveValue(1000000)
    expect(screen.getByLabelText('历史压缩比例')).toHaveValue('0.3')
    expect(screen.getByLabelText('周记忆上限')).toHaveValue(100)

    fireEvent.click(screen.getByRole('button', { name: '权限边界' }))
    expect(await screen.findByRole('switch', { name: '使用共享知识库' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.queryByRole('switch', { name: '拓展数据实时注入' })).not.toBeInTheDocument()
    expect(screen.queryByRole('switch', { name: '感知数据实时注入' })).not.toBeInTheDocument()
    expect(screen.getByLabelText('插件白名单输入')).toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: '读取' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: '写入' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: '删除' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: '外部操作' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '版本查看' }))
    expect(await screen.findByText('当前版本')).toBeInTheDocument()
    expect(screen.getAllByText('v0.2.0').length).toBeGreaterThanOrEqual(5)
    expect(screen.getByText('配套 Kemo 网关')).toBeInTheDocument()
    expect(screen.getByText('v0.8.2')).toBeInTheDocument()
    expect(screen.getByText('Schema 1')).toBeInTheDocument()
    expect(screen.getAllByText('核心引擎').length).toBeGreaterThan(0)
    expect(screen.getByText('只读')).toBeInTheDocument()
    expect(screen.getByText('配置 Schema 版本')).toBeInTheDocument()
    expect(await screen.findByLabelText('配置结构 Schema 版本')).toHaveTextContent('1')
    expect(screen.getByLabelText('卡片目标 Schema')).toHaveTextContent('1')
    expect(screen.getByLabelText('记忆目标 Schema')).toHaveTextContent('5')
    expect(screen.getByLabelText('记忆实际 Schema')).toHaveTextContent('4')
    expect(await screen.findByText('发现新版本 v0.3.0')).toBeInTheDocument()
    expect(screen.getByText('python update.py --module all')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '复制更新命令' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '立即更新' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '运行限制' }))
    expect(await screen.findByLabelText('工具调用超时')).toHaveValue(240)
    expect(screen.queryByLabelText('单轮最大工具调用数')).not.toBeInTheDocument()
    expect(screen.getByLabelText('单个工具最大连续使用上限')).toHaveValue(8)
    expect(screen.getByLabelText('工具参数异常重试次数')).toHaveValue(2)
    expect(screen.getByRole('switch', { name: '自动接受任务计划' })).toHaveAttribute('aria-checked', 'false')
    fireEvent.click(screen.getByRole('button', { name: '重启智能体' }))
    const restartDialog = screen.getByRole('alertdialog', { name: '确认重启智能体' })
    expect(restartDialog.querySelector('.ki-on-show.ki-anim-shake')).toBeInTheDocument()
    expect(restartDialog.parentElement?.parentElement).toBe(document.body)
    expect(screen.getByText('您确定要重启吗？')).toBeInTheDocument()
    expect(screen.getByText(/智能体在执行任务时重启可能会出现故障/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '确认重启' }))
    expect(await screen.findByText(/重启请求已提交/)).toBeInTheDocument()
  })

  it.each([
    [true, '请通过原安装渠道更新。'],
    [false, '部分本地版本较新，请先检查版本差异。'],
  ] as const)('版本页不推荐不可执行的整包更新，部署安装：%s', async (managed, message) => {
    server.use(http.get('/api/version/check', () => HttpResponse.json({
      status: 'update_available', local_version: '1.5.0', remote_version: '1.5.0', managed_install: managed,
      root_update_available: false,
      components: [
        { id: 'web', description: 'Web', local_version: '1.5.0', remote_version: '1.6.0', status: 'update_available' },
        { id: 'core', description: 'Core', local_version: '1.5.0', remote_version: '1.4.0', status: 'local_newer' },
      ],
      commands: managed ? undefined : { check: 'python update.py --check', recommended: 'python update.py --check' },
    })))
    renderPage('settings', 'version')
    expect(await screen.findByText(message)).toBeVisible()
    expect(screen.getByText('发现组件更新')).toBeVisible()
    expect(screen.queryByText('推荐：完整更新')).not.toBeInTheDocument()
    if (managed) expect(screen.queryByRole('button', { name: '复制更新命令' })).not.toBeInTheDocument()
    else expect(screen.getByText('python update.py --check')).toBeVisible()
  })

  it.each([
    ['uninitialized', '未初始化'], ['unavailable', '不可读取'],
  ] as const)('记忆库 %s 时，只有进入版本页才读取实况且不显示旧配置值', async (state, label) => {
    const probes: string[] = []
    server.use(http.get('/api/users/kesepain/settings', ({ request }) => {
      const probe = new URL(request.url).searchParams.get('include_storage_status')
      if (probe) probes.push(probe)
      return HttpResponse.json({ user: 'kesepain', users: ['kesepain'],
        schema_versions: { config_schema: 1, card_schema: 1, memory_storage_schema: 3 },
        ...(probe ? { memory_storage: { target_schema: 5, current_schema: null, state } } : {}),
      })
    }))
    renderPage('settings', 'users')
    expect(await screen.findByText('当前没有其他可切换用户。')).toBeVisible()
    expect(probes).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: '版本查看' }))
    await waitFor(() => expect(screen.getByLabelText('记忆实际 Schema')).toHaveTextContent(label))
    expect(screen.getByLabelText('记忆目标 Schema')).toHaveTextContent('5')
    expect(probes).toEqual(['true'])
  })

  it.each([
    ['about', '关于 Kemo'],
    ['licenses', '项目许可'],
    ['developer', '开发者与维护者'],
  ])('可直接打开只读栏目 %s，不检查版本或读写运行配置', async (tab, title) => {
    const unexpected: string[] = []
    server.use(
      http.get('/api/version/check', () => {
        unexpected.push('version check')
        return new HttpResponse(null, { status: 500 })
      }),
      http.patch('/api/*', () => {
        unexpected.push('configuration write')
        return new HttpResponse(null, { status: 500 })
      }),
      ...['/api/global-config', '/api/users/kesepain/config/full', '/api/users/kesepain/settings'].map(path => http.get(path, () => {
        unexpected.push(path)
        return new HttpResponse(null, { status: 500 })
      })),
      http.get('/licenses/manifest.json', () => new HttpResponse(null, { status: 404 })),
      http.get('/licenses/components.json', () => new HttpResponse(null, { status: 404 })),
    )
    renderPage('settings', tab)
    expect(await screen.findByRole('heading', { name: title })).toBeInTheDocument()
    const detail = within(screen.getByRole('heading', { name: title }).closest('section')!)
    expect(screen.queryByRole('button', { name: /^保存/ })).not.toBeInTheDocument()
    if (tab === 'about') {
      const mark = detail.getByRole('img', { name: 'kemo-agent' })
      expect(mark.getAttribute('src')).toMatch(/\/kemo-agent\.ico$/)
      expect(mark).toHaveAttribute('width', '126')
      expect(mark).toHaveAttribute('height', '126')
      expect(screen.getByRole('link', { name: 'github.com/kesepain-KE/kemo-agent' })).toHaveAttribute('rel', 'noopener noreferrer')
      expect(screen.getByRole('heading', { name: 'Kemo 生态' })).toBeInTheDocument()
    } else if (tab === 'developer') {
      const avatar = detail.getByRole('img', { name: 'kesepain' })
      expect(avatar).toHaveAttribute('src', 'https://avatars.githubusercontent.com/u/157551852?v=4')
      expect(avatar).toHaveAttribute('width', '126')
      expect(avatar).toHaveAttribute('height', '126')
      expect(screen.getByText('kesepain', { selector: '.settings-info strong' })).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'kesepain.com' })).toHaveAttribute('target', '_blank')
      const publicLinks = within(screen.getByRole('heading', { name: '公开链接' }).closest('section')!)
      expect(publicLinks.getByText('联系邮箱')).toBeInTheDocument()
      expect(publicLinks.getByRole('link', { name: 'kesepain@kesepain.com' })).toHaveAttribute('href', 'mailto:kesepain@kesepain.com')
    } else {
      expect(await screen.findByRole('alert')).toHaveTextContent('许可清单未随此构建提供')
    }
    fireEvent.click(screen.getByRole('button', { name: '关于 Kemo' }))
    expect(await screen.findByRole('heading', { name: '关于 Kemo' })).toBeInTheDocument()
    expect(unexpected).toEqual([])
  })

  it('无效配置栏目仍回退到外观与主题', async () => {
    renderPage('settings', 'unsupported')
    expect(await screen.findByRole('radiogroup', { name: '界面主题' })).toBeInTheDocument()
  })

  it('chat 协议保存后不请求 Kemo 模型目录', async () => {
    let modelDiscoveryCalls = 0
    let chatDiscoveryCalls = 0
    server.use(http.get('/api/users/kesepain/config/full', () => HttpResponse.json({
      user: 'kesepain',
      config: { provider: { type: 'chat', model: 'test-model', base_url: 'http://127.0.0.1:8741', api_key: '***', stream: false, reasoning_effort: 'medium' } },
      redacted_paths: ['provider.api_key'],
    })), http.get('/api/users/kesepain/provider/chat-models', () => {
      chatDiscoveryCalls += 1
      return HttpResponse.json({
        user: 'kesepain', protocol: 'chat', api_valid: true, count: 1,
        data: [{ id: 'chat-visible-model', object: 'model', owned_by: 'provider' }],
      })
    }), http.get('/api/users/kesepain/provider/models', () => {
      modelDiscoveryCalls += 1
      return HttpResponse.json({ user: 'kesepain', protocol: 'kemo', api_valid: true, count: 0, data: [] })
    }))
    renderPage('settings')
    fireEvent.click(await screen.findByRole('button', { name: '模型与 Provider' }))
    expect(await screen.findByRole('combobox', { name: 'Provider 类型' })).toHaveTextContent('chat')
    fireEvent.click(await screen.findByRole('button', { name: '保存模型与 Provider' }))
    expect(await screen.findByText('模型与 Provider 已保存')).toBeInTheDocument()
    expect(modelDiscoveryCalls).toBe(0)
    expect(screen.queryByText(/Kemo API 已验证/)).not.toBeInTheDocument()
    expect(screen.queryByText('可选择')).not.toBeInTheDocument()
    expect(await screen.findByRole('button', { name: '主模型选择模型' })).toBeInTheDocument()
    expect(chatDiscoveryCalls).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '主模型选择模型' }))
    expect(screen.getByText('Chat · Provider 模型 API')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('option', { name: /chat-visible-model/ }))
    expect(screen.getByLabelText('模型')).toHaveValue('chat-visible-model')
  })

  it('Kemo 模型目录为空时保留传统自由输入模式', async () => {
    server.use(http.get('/api/users/kesepain/provider/models', () => HttpResponse.json({
      user: 'kesepain', protocol: 'kemo', api_valid: true, count: 0, data: [],
    })))
    renderPage('settings')
    fireEvent.click(await screen.findByRole('button', { name: '模型与 Provider' }))
    expect(await screen.findByText('Kemo API 已验证，但当前密钥没有可用的 LLM 模型')).toBeInTheDocument()
    expect(screen.getByLabelText('模型')).not.toHaveAttribute('list')
    expect(screen.queryByText('可选择')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '主模型选择模型' })).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('模型'), { target: { value: 'manual-model' } })
    expect(screen.getByLabelText('模型')).toHaveValue('manual-model')
  })

  it('Kemo 配置页随所选模型切换动态思考档位并禁用非推理模型', async () => {
    server.use(
      http.get('/api/users/kesepain/config/full', () => HttpResponse.json({
        user: 'kesepain',
        config: {
          provider: { type: 'kemo', model: 'dynamic-model', base_url: 'http://127.0.0.1:8741', api_key: '***', stream: true, reasoning_effort: 'medium' },
        },
        redacted_paths: ['provider.api_key'],
      })),
      http.get('/api/users/kesepain/provider/models', () => HttpResponse.json({
        user: 'kesepain', protocol: 'kemo', api_valid: true, count: 2,
        data: [
          { id: 'dynamic-model', object: 'kemo.model', provider_id: 'test', provider_model: 'dynamic', task: 'llm', capabilities_available: true, capabilities_url: '/model/models/dynamic-model/capabilities' },
          { id: 'plain-model', object: 'kemo.model', provider_id: 'test', provider_model: 'plain', task: 'llm', capabilities_available: true, capabilities_url: '/model/models/plain-model/capabilities' },
        ],
      })),
      http.get('/api/users/kesepain/provider/model-capabilities', ({ request }) => {
        const model = new URL(request.url).searchParams.get('model') || ''
        const supported = model !== 'plain-model'
        return HttpResponse.json({
          user: 'kesepain', protocol: 'kemo', api_valid: true, model, stale: false, warning: '',
          capabilities: {
            model, task: 'llm', input_modalities: ['text'], output_modalities: ['text'], streaming: true,
            reasoning: { supported, efforts: supported ? ['none', 'minimal', 'ultra'] : [], summary: supported, persisted_state: false },
            tools: { function_calling: true, parallel_calls: false, multimodal_results: false },
            structured_output: true, metadata: {},
            extensions: supported ? { reasoning_policy: { mode: 'mapped', logical_efforts: ['minimal', 'ultra'], collapsed: true } } : {},
          },
        })
      }),
    )

    renderPage('settings')
    fireEvent.click(await screen.findByRole('button', { name: '模型与 Provider' }))
    const effortSelect = await screen.findByRole('combobox', { name: '思考强度' })
    await waitFor(() => expect(effortSelect).toHaveTextContent('极少'))
    expect(screen.getByText(/部分档位会映射到相同的上游强度/)).toBeInTheDocument()
    fireEvent.click(effortSelect)
    expect(screen.getByRole('option', { name: /极少.*几乎不思考/ })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: /ultra.*Kemo 网关声明档位/ })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /none/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /中.*均衡/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('option', { name: /ultra.*Kemo 网关声明档位/ }))

    fireEvent.change(screen.getByLabelText('模型'), { target: { value: 'plain-model' } })
    await waitFor(() => expect(screen.getByRole('combobox', { name: '思考强度' })).toHaveTextContent('推理不可用'))
    expect(screen.getByRole('combobox', { name: '思考强度' })).toBeDisabled()
    expect(screen.getByText(/运行时不会向 Kemo 网关提交 reasoning 参数/)).toBeInTheDocument()
  })

  it('重启被运行态拦截后允许经二次确认强制重启', async () => {
    const restartBodies: Array<{ port: number; force?: boolean }> = []
    server.use(http.post('/api/system/restart', async ({ request }) => {
      const body = await request.json() as { port: number; force?: boolean }
      restartBodies.push(body)
      if (!body.force) {
        return HttpResponse.json({ error: { code: 'conflict', message: '存在正在运行的对话，请结束当前响应后再重启智能体', status: 409 } }, { status: 409 })
      }
      return HttpResponse.json({ ok: true, port: body.port, helper_pid: 4321 })
    }))

    renderPage('settings')
    fireEvent.click(await screen.findByRole('button', { name: '运行限制' }))
    fireEvent.click(await screen.findByRole('button', { name: '重启智能体' }))
    fireEvent.click(screen.getByRole('button', { name: '确认重启' }))

    expect(await screen.findByText('存在正在运行的对话，请结束当前响应后再重启智能体')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '强制重启' }))
    const forceDialog = screen.getByRole('alertdialog', { name: '确认强制重启智能体' })
    expect(within(forceDialog).getByText(/绕过运行状态检查/)).toBeInTheDocument()
    fireEvent.click(within(forceDialog).getByRole('button', { name: '确认强制重启' }))

    expect(await screen.findByText(/强制重启请求已提交/)).toBeInTheDocument()
    expect(restartBodies).toHaveLength(2)
    expect(restartBodies[0].force).toBeUndefined()
    expect(restartBodies[1]).toEqual({ port: restartBodies[0].port, force: true })
  })

  it('用户资料读取并原子保存人格 Markdown', async () => {
    renderPage('profile')
    expect(await screen.findByRole('heading', { name: '身份与人格' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '编辑用户人格' }))
    const editor = await screen.findByLabelText('用户人格 Markdown')
    expect(editor).toHaveValue('# 用户人格')
    expect(screen.getByRole('button', { name: '编辑用户人格' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: '编辑全局人格' })).toBeDisabled()
    fireEvent.change(editor, { target: { value: '# 更新后的用户人格' } })
    fireEvent.click(screen.getByRole('button', { name: '保存用户人格' }))
    expect(await screen.findByText('用户人格已原子写入。')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '编辑用户人格' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '下载用户人格' })).toBeInTheDocument()
    const userActions = screen.getByRole('button', { name: '下载用户人格' }).parentElement
    expect(userActions).toHaveClass('profile-editor-actions')
    expect(within(userActions!).getAllByRole('button').map(button => button.getAttribute('aria-label') || button.textContent?.trim()))
      .toEqual(['下载用户人格', '保存用户人格'])
    fireEvent.click(screen.getByRole('button', { name: '预览用户人格' }))
    expect(screen.getByLabelText('用户人格 Markdown 预览')).toHaveTextContent('更新后的用户人格')
    expect(screen.getByLabelText('全局人格 Markdown 预览')).toHaveTextContent('全局人格')
    expect(screen.getByRole('button', { name: '下载全局人格' })).toBeInTheDocument()
    expect(screen.queryByLabelText('全局人格 Markdown')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /保存全局人格/ })).not.toBeInTheDocument()
    const globalActions = screen.getByRole('button', { name: '下载全局人格' }).parentElement
    expect(globalActions).toHaveClass('profile-editor-actions')
    expect(within(globalActions!).getAllByRole('button')).toHaveLength(1)
    expect(screen.queryByText('全局安全边界')).not.toBeInTheDocument()
  })
})
