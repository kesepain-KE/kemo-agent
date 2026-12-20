import { t as tr } from '../i18n'
import { icon, h, fmtRelative, fill, fmtThousands, copyText, buildTokenChart, statusBadge, Api, emptyState, clamp, fmtDateTime, fmtDuration, makePager, fmtBytes } from './shared.js'
/* ============================================================================
   运行诊断 · 分区详情与日志
   ========================================================================= */

export const RUNTIME_TABS = [
  { key: 'prompt', label: '系统提示词上下文', icon: 'fileCode' },
  { key: 'tokens', label: '今日 Token', icon: 'activity' },
  { key: 'api', label: '用户 API 配置', icon: 'cpu' },
  { key: 'external', label: '外部组件与路由', icon: 'route' },
  { key: 'maintenance', label: '调度与维护', icon: 'workflow' },
  { key: 'storage', label: '存储与性能', icon: 'database' },
  { key: 'logs', label: '运行日志', icon: 'terminal' },
];

const runtimeBadge = state => statusBadge(state, {
  injected: '已注入', truncated: '已截断', loaded: '已加载', offline: tr('未连接'),
}[state]);

export function renderStatusPanel(ctx, view) {
  let closeLogs;
  const panels = { prompt: drawPromptTab, tokens: drawTokensTab, api: drawApiTab, external: drawExternalTab,
    maintenance: drawMaintenanceTab, storage: drawStorageTab };
  const element = view.tab === 'logs' ? drawLogsTab() : panels[view.tab](view.runtime, view);
  return { element, dispose: () => closeLogs?.() };

  /* ---- 系统提示词 ---- */
  function drawPromptTab(R) {
    const names = {
      user_soul: '用户人格', global_soul: '全局人格', agents: '运行手册',
      global_agents: '全局子智能体', user_agents: '用户子智能体', plugins: '工具插件',
      skills: '技能指令', permanent_memory: tr('永久记忆'),
      important_memory: tr('临时重要记忆'), task_plan: tr('任务计划'), expand_data: '拓展数据',
      perception: '感知数据',
      agents_manual: '运行手册', global_subagent_registry: '全局子智能体',
      user_subagent_registry: '用户子智能体',
      'temporary_memory:half_year': tr('半年记忆'), 'temporary_memory:one_month': '月记忆',
      'temporary_memory:seven_days': '周记忆',
    };
    return h('div.card.runtime-prompt-panel',
      h('div.card-head',
        h('div.section-title', { style: { fontSize: 'var(--t-sm)' } },
          h('span', { html: icon('fileCode', 'icon-sm') }), tr('系统提示词与拼接状态')),
        h('div.runtime-prompt-summary',
          h('span', `${fmtThousands(R.prompt.total_chars)} 字符`),
          h('span', `约 ${fmtThousands(R.prompt.estimated_tokens)} Tokens`),
          h('span.badge', tr('估算值')),
        ),
      ),
      h('div.runtime-prompt-layout',
        h('div.doc-content.runtime-prompt-content',
          ctx.mountMarkdown(R.prompt.content || '（本次提示词为空）', { readOnly: true })),
        h('div.runtime-prompt-components',
          h('table.table',
            h('thead', h('tr', h('th', tr('模块')), h('th', tr('状态')), h('th.num', 'Tokens（估算）'), h('th', tr('来源')))),
            h('tbody', (R.prompt.components || []).map(c => h('tr',
              h('td', h('div', names[c.name] || c.name),
                h('small', `${c.injected_items}/${c.original_items} 项 · ${fmtThousands(c.chars)} 字符`)),
              h('td', runtimeBadge(c.state)),
              h('td.num', fmtThousands(c.tokens)),
              h('td', h('button.icon-btn', {
                title: (c.source_files || []).join('\n') || tr('无来源文件'),
                'aria-label': `复制 ${names[c.name] || c.name} 来源文件`,
                onclick: () => { void copyText((c.source_files || []).join('\n')); },
              }, h('span', { html: icon('copy', 'icon-sm') }))),
            ))),
          ),
          !R.prompt.components?.length ? emptyState({ title: tr('本次暂无拼接组件') }) : null,
        ),
      ),
    );
  }

  /* ---- Token ---- */
  function drawTokensTab(R) {
    const wrap = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-5)' } });
    const tk = R.tokens;

    wrap.appendChild(h('div.card.card-pad',
      h('div', { style: { display: 'flex', alignItems: 'baseline', gap: 'var(--s-3)', marginBottom: 'var(--s-4)', flexWrap: 'wrap' } },
        h('div', { style: { fontSize: 'var(--t-sm)', fontWeight: '600' } }, `自然日 ${tk.date}（${tk.timezone}）`),
        tk.estimated ? h('span.badge.badge-warning', tr('含估算值')) : null,
        h('div', { style: { flex: '1' } }),
        h('span', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)' } }, `共 ${tk.request_count} 次请求`),
      ),
      h('div.metric-grid',
        h('div.metric', h('div.metric-label', tr('发送')), h('div.metric-value', fmtThousands(tk.sent_tokens))),
        h('div.metric', h('div.metric-label', tr('接收')), h('div.metric-value', fmtThousands(tk.received_tokens))),
        h('div.metric', h('div.metric-label', tr('合计')), h('div.metric-value', fmtThousands(tk.total_tokens))),
        h('div.metric', h('div.metric-label', tr('缓存命中')), h('div.metric-value', `${Number(tk.cache_rate).toFixed(1)}%`)),
        h('div.metric', h('div.metric-label', tr('缓存 Token')), h('div.metric-value', fmtThousands(tk.cached_tokens))),
      ),
    ));

    wrap.appendChild(h('div.card.card-pad',
      h('div.section-title', { style: { marginBottom: 'var(--s-3)' } },
        h('span', { html: icon('activity', 'icon-sm') }), tr('24 小时趋势')),
      (() => {
        return buildTokenChart(tk.trend);
      })(),
      h('div', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)', marginTop: 'var(--s-3)' } },
        '时间粒度为小时，按上海自然日切分。'),
    ));

    wrap.appendChild(h('div.card', { style: { overflow: 'hidden' } },
      h('div.card-head', h('div.section-title', { style: { fontSize: 'var(--t-sm)' } }, tr('按小时明细'))),
      h('div.table-wrap', { style: { border: 'none', borderRadius: '0' } },
        h('table.table',
          h('thead', h('tr', h('th', tr('小时')), h('th.num', tr('Token 合计')))),
          h('tbody', tk.trend.map((t, index) => h('tr',
            h('td.mono', index + ':00'),
            h('td.num', fmtThousands(t)),
          ))),
        ),
      ),
    ));
    return wrap;
  }

  /* ---- API 配置 ---- */
  function drawApiTab(R, { context, capability, capabilityPending, capabilityError }) {
    const configuredContext = R.api.context_tokens ?? context?.max_tokens;
    const limits = Object.fromEntries(['context_window', 'max_input_tokens', 'max_output_tokens'].map(key =>
      [key, capability?.limits?.[key] ?? capability?.extensions?.limits?.[key]]));
    const hasCapabilities = Boolean(limits.context_window || limits.max_input_tokens || limits.max_output_tokens || capability?.input_modalities?.length);
    const modelLabels = {
      default: '默认子智能体', cheap: '轻量子智能体', reasoning: '推理子智能体',
      vision: '视觉理解', image_generation: '图片生成', image_edit: '图片编辑',
      audio_transcription: '音频转写', speech_generation: '语音生成',
      speech_to_speech: '语音转换', video_understanding: '视频理解', video_generation: '视频生成',
      file_understanding: '文件理解',
    };
    const modelGroup = (title, values) => h('div.runtime-api-group',
      h('div.doc-label', title),
      h('div.desc-list', Object.entries(values || {}).map(([key, value]) =>
        h('div.desc-row', h('span.desc-key', modelLabels[key] || key),
          h('span.desc-val.mono', value || '沿用主模型')))),
      !Object.keys(values || {}).length ? h('div.runtime-muted', '未单独配置') : null,
    );
    return h('div.card.card-pad',
      h('div', { style: { display: 'flex', alignItems: 'center', gap: 'var(--s-3)', marginBottom: 'var(--s-4)' } },
        h('div.section-title', { style: { fontSize: 'var(--t-sm)' } }, h('span', { html: icon('cpu', 'icon-sm') }), tr('用户 API 配置')),
        h('div', { style: { flex: '1' } }),
        R.api.configured ? h('span.badge.badge-success', tr('已配置')) : h('span.badge.badge-warning', tr('待配置')),
        h('button.btn.btn-ghost.btn-sm', { onclick: () => ctx.navigate('/settings', { tab: 'provider' }) },
          h('span', { html: icon('settings', 'icon-sm') }), tr('编辑配置')),
      ),
      h('div.banner.banner-info', { style: { marginBottom: 'var(--s-4)' } },
        h('span', { html: icon('shield') }),
        h('div', '凭据按来源脱敏展示，占位符不代表真实密钥；实际密钥只在明确修改时提交。'),
      ),
      h('div.desc-list',
        h('div.desc-row', h('span.desc-key', tr('协议类型')), h('span.desc-val', R.api.type + (R.api.type === 'kemo' ? '（Kemo 协议）' : '（OpenAI 兼容）'))),
        h('div.desc-row', h('span.desc-key', 'Base URL'), h('span.desc-val.mono', R.api.base_url)),
        h('div.desc-row', h('span.desc-key', tr('主模型')), h('span.desc-val.mono', R.api.model)),
        h('div.desc-row', h('span.desc-key', tr('思考档位')), h('span.desc-val', h('span.badge.badge-accent', R.api.thinking_effort))),
        h('div.desc-row', h('span.desc-key', tr('凭据来源')), h('span.desc-val',
          h('span.badge', R.api.credential_source === 'inline' ? tr('配置文件内联') : R.api.credential_source === 'environment' ? tr('环境变量') : tr('缺失')))),
        h('div.desc-row', h('span.desc-key', tr('流式')), h('span.desc-val', R.api.stream === undefined ? tr('未提供') : R.api.stream ? tr('已开启') : tr('已关闭'))),
        h('div.desc-row', h('span.desc-key', tr('请求超时')), h('span.desc-val', R.api.timeout == null ? tr('未提供') : `${R.api.timeout} 秒`)),
        h('div.desc-row', h('span.desc-key', '配置上下文上限'), h('span.desc-val.tnum', configuredContext == null ? tr('未提供') : `${fmtThousands(configuredContext)} tokens`)),
        h('div.desc-row', h('span.desc-key', '配置输入模态'), h('span.desc-val', (R.api.input_modalities || []).join(' / ') || '未单独声明')),
      ),
      h('div.runtime-api-models',
        modelGroup(tr('子智能体模型'), R.api.agent_models),
        modelGroup(tr('多模态模型'), R.api.multimodal_models),
        modelGroup(tr('多模态路由'), R.api.multimodal_routing),
      ),
      h('div', { style: { marginTop: 'var(--s-5)' } },
        h('div.doc-label', { style: { marginBottom: '8px' } }, tr('模型能力声明')),
        capabilityError ? h('div.banner.banner-warning', { role: 'alert' }, capabilityError) : null,
        capabilityPending ? h('div.runtime-muted', { role: 'status' }, tr('读取能力中…')) :
          !hasCapabilities && !capabilityError ? h('div.runtime-muted', R.api.type === 'chat'
            ? 'Chat 协议未提供模型能力声明，以上为实际配置值。'
            : '模型能力声明暂不可用，以上为实际配置值。') : null,
        hasCapabilities ? 
        h('div.desc-list',
          h('div.desc-row', h('span.desc-key', tr('输入模态')), h('span.desc-val',
            h('div', { style: { display: 'flex', gap: '5px', flexWrap: 'wrap' } },
              (capability.input_modalities || []).map((m) => h('span.badge', m))))),
          h('div.desc-row', h('span.desc-key', tr('输出模态')), h('span.desc-val',
            h('div', { style: { display: 'flex', gap: '5px' } },
              (capability.output_modalities || []).map((m) => h('span.badge', m))))),
          h('div.desc-row', h('span.desc-key', tr('推理支持')), h('span.desc-val',
            capability.reasoning.supported
              ? `支持 · 档位 ${capability.reasoning.efforts.join(' / ')}`
              : tr('不支持'))),
          h('div.desc-row', h('span.desc-key', tr('工具能力')), h('span.desc-val',
            `并行调用 ${capability.tools.parallel_calls ? tr('支持') : tr('不支持')} · 多模态结果 ${capability.tools.multimodal_results ? tr('支持') : tr('不支持')}`)),
          ...[['模型上下文窗口', 'context_window'], ['模型最大输入', 'max_input_tokens'], ['模型最大输出', 'max_output_tokens']].map(([label, key]) =>
            h('div.desc-row', h('span.desc-key', tr(label)), h('span.desc-val.tnum', limits[key] ? fmtThousands(limits[key]) + ' tokens' : tr('模型未声明')))),
        ) : null,
      ),
    );
  }

  /* ---- 外部组件 ---- */
  function drawExternalTab(R) {
    const componentCard = (item, kind) => h('article.runtime-component-card',
      h('div.runtime-component-head',
        h('span', { html: icon(kind, 'icon-sm') }),
        h('strong', item.name || item.id),
        item.scope ? h('span.badge', item.scope) : null,
      ),
      h('div.runtime-component-badges', runtimeBadge(item.state), runtimeBadge(item.health)),
      h('p.runtime-component-description', item.description || '暂无状态说明'),
      item.platform ? h('div.runtime-component-meta',
        h('span', item.platform),
        h('span', item.latency_ms == null ? '延迟未提供' : `${item.latency_ms} ms`),
        item.last_check ? h('span', `检测 ${fmtRelative(item.last_check)}`) : null,
      ) : item.updated_at ? h('div.runtime-component-meta', `更新 ${fmtRelative(
        typeof item.updated_at === 'number' && item.updated_at < 1e12 ? item.updated_at * 1000 : item.updated_at
      )}`) : null,
    );
    const group = (title, items, kind) => h('section.runtime-component-group',
      h('div.section-title', h('span', { html: icon(kind, 'icon-sm') }), title,
        h('span.badge', `${items.filter(item => item.health === 'healthy').length} / ${items.length} 健康`)),
      h('div.runtime-component-grid', items.map(item => componentCard(item, kind))),
      !items.length ? emptyState({ title: tr('暂无模块'), icon: kind }) : null,
    );
    return h('div.runtime-external-layout',
      h('div.card.card-pad.runtime-component-panel',
        h('div.section-title', tr('外部组件')),
        h('div.runtime-health-groups',
          group(tr('感知组件'), R.components.sense || [], 'sense'),
          group(tr('拓展组件'), R.components.expand || [], 'expand'),
        ),
      ),
      h('div.runtime-route-column',
        h('div.card.card-pad', group(tr('消息路由'), R.message_routes.routes || [], 'route')),
        h('div.card.card-pad',
          h('div.section-title', h('span', { html: icon('server', 'icon-sm') }), tr('运行时宿主')),
          h('div.runtime-component-grid', Object.entries(R.runtime_host.components || {}).map(([key, value]) =>
            h('article.runtime-component-card', h('strong', key), statusBadge(value.state || 'unknown')))),
          !Object.keys(R.runtime_host.components || {}).length ? h('div.runtime-muted', '当前无宿主组件') : null,
        ),
      ),
    );
  }

  /* ---- 调度与维护 ---- */
  function drawMaintenanceTab(R) {
    const wrap = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-5)' } });
    wrap.appendChild(h('div.card.card-pad',
      h('div.section-title', { style: { marginBottom: 'var(--s-4)' } }, h('span', { html: icon('memory', 'icon-sm') }), tr('记忆更新')),
      h('div.metric-grid',
        h('div.metric', h('div.metric-label', tr('今日更新')), h('div.metric-value', String(R.memory.updated_today))),
        h('div.metric', h('div.metric-label', tr('今日晋升')), h('div.metric-value', String(R.memory.upgraded_today))),
        h('div.metric', h('div.metric-label', tr('晋升跟踪')), h('div.metric-value', String(R.memory.upgrade_tracking))),
      ),
      h('div.table-wrap', { style: { marginTop: 'var(--s-4)' } },
        h('table.table',
          h('thead', h('tr', h('th', tr('层级')), h('th', tr('文件')), h('th.num', tr('权重')), h('th', tr('更新时间')))),
          h('tbody', (R.memory.updates || []).map((u) => h('tr',
            h('td', h('span', { class: 'scope-tag scope-user' }, u.tier)),
            h('td.mono', { style: { fontSize: 'var(--t-2xs)' } }, u.filename),
            h('td.num', String(u.weight)),
            h('td', { style: { fontSize: 'var(--t-xs)', color: 'var(--text-tertiary)' } }, fmtRelative(u.updated_at)),
          ))),
        ),
      ),
    ));

    wrap.appendChild(h('div.card.card-pad',
      h('div.section-title', { style: { marginBottom: 'var(--s-4)' } }, h('span', { html: icon('tasks', 'icon-sm') }), tr('任务与调度')),
      h('div.metric-grid',
        h('div.metric', h('div.metric-label', tr('执行中计划')), h('div.metric-value', String(R.tasks.summary.active_plans))),
        h('div.metric', h('div.metric-label', tr('等待计划')), h('div.metric-value', String(R.tasks.summary.waiting_plans))),
        h('div.metric', h('div.metric-label', tr('启用调度')), h('div.metric-value', String(R.tasks.summary.enabled_crons))),
        h('div.metric', h('div.metric-label', tr('已完成')), h('div.metric-value', String(R.tasks.summary.completed_plans))),
      ),
      h('div', { style: { marginTop: 'var(--s-4)' } },
        h('div.doc-label', { style: { marginBottom: '8px' } }, '系统维护 Cron'),
        h('div.desc-list',
          h('div.desc-row', h('span.desc-key', '跟踪状态'), h('span.desc-val', R.system_cron.tracking ? h('span', { style: { color: 'var(--success)' } }, '已跟踪') : '未跟踪')),
          h('div.desc-row', h('span.desc-key', tr('任务数')), h('span.desc-val.tnum', String(R.system_cron.tasks.length))),
          h('div.desc-row', h('span.desc-key', tr('执行记录')), h('span.desc-val.tnum', String(R.system_cron.executions.length))),
        ),
      ),
      R.system_cron.user_retry_stats ? h('div', { style: { marginTop: 'var(--s-4)' } },
        h('div.doc-label', tr('用户定时任务重试')),
        h('div.desc-list',
          h('div.desc-row', h('span.desc-key', tr('统计样本数')),
            h('span.desc-val.tnum', String(R.system_cron.user_retry_stats.sample_size))),
          h('div.desc-row', h('span.desc-key', tr('重试执行次数')),
            h('span.desc-val.tnum', String(R.system_cron.user_retry_stats.retry_attempts))),
          h('div.desc-row', h('span.desc-key', tr('重试成功率')),
            h('span.desc-val.tnum', R.system_cron.user_retry_stats.retry_success_rate == null
              ? '—' : `${R.system_cron.user_retry_stats.retry_success_rate}%`)),
          h('div.desc-row', h('span.desc-key', tr('超时重试次数')),
            h('span.desc-val.tnum', String(R.system_cron.user_retry_stats.timeout_retries))),
        ),
      ) : null,
      h('button.btn.btn-ghost.btn-sm', { style: { marginTop: 'var(--s-3)' }, onclick: () => ctx.navigate('/tasks') },
        tr('在任务中枢查看'), h('span', { html: icon('arrowRight', 'icon-sm') })),
    ));
    return wrap;
  }

  function drawStorageTab(R) {
    const data = R.storage;
    if (!data) return h('div.runtime-muted', tr('服务端未返回此分区'));
    const labels = { history: tr('对话历史'), memory: tr('记忆'), agents: tr('子智能体'),
      plans: tr('任务计划'), logs: tr('全局运行日志') };
    const at = Date.parse(R.generated_at);
    const prev = ctx.viewState.storage;
    if (prev?.at !== at) {
      const seconds = (at - prev?.at) / 1000;
      const comparable = seconds >= 1 && seconds <= 90 && data.process_started_at != null &&
        prev?.start === data.process_started_at && prev.bytes != null && data.write_bytes != null &&
        data.write_bytes >= prev.bytes;
      ctx.viewState.storage = { at, start: data.process_started_at, bytes: data.write_bytes,
        rate: comparable ? Math.round((data.write_bytes - prev.bytes) / seconds) : null };
    }
    const rate = ctx.viewState.storage.rate;
    const metric = (label, value) => h('div.metric',
      h('div.metric-label', label), h('div.metric-value', value));
    const title = (name, label) => h('div.section-title', { style: { marginBottom: 'var(--s-4)' } },
      h('span', { html: icon(name, 'icon-sm') }), label);
    const gap = { marginTop: 'var(--s-4)' };
    return h('div',
      h('div.card.card-pad',
        title('database', tr('数据库占用')),
        h('div.metric-grid',
          metric(tr('主文件与 WAL 合计'), fmtBytes(data.total_bytes)),
          metric(tr('所在磁盘可用空间'), fmtBytes(data.disk_free_bytes)),
          metric(tr('更新时间'), fmtDateTime(R.generated_at, { timeOnly: true }))),
        h('div.table-wrap', { style: { ...gap, overflowX: 'auto' } }, h('table.table',
          h('thead', h('tr', h('th', tr('类型')), h('th.num', tr('主文件')),
            h('th.num', 'WAL'), h('th.num', tr('合计')))),
          h('tbody', data.databases.map(row => h('tr',
            h('td', labels[row.key]), h('td.num', fmtBytes(row.main_bytes)),
            h('td.num', row.state === 'missing' ? '—' : fmtBytes(row.wal_bytes)),
            h('td.num', row.state === 'available' ? fmtBytes(row.main_bytes + row.wal_bytes)
              : h('span.runtime-muted', tr(row.state === 'missing' ? '未创建' : '读取失败'))))))))),
      h('div.card.card-pad', { style: gap },
        title('activity', tr('Web 进程')),
        h('div.metric-grid',
          metric(tr('常驻内存'), fmtBytes(data.rss_bytes)),
          metric(tr('累计读取'), fmtBytes(data.read_bytes)),
          metric(tr('累计写入'), fmtBytes(data.write_bytes)),
          metric(tr('区间平均写入'), rate == null ? '—' : fmtBytes(rate) + '/s')),
        h('div.runtime-muted', { style: gap },
          tr('读写量从进程启动时累计，不等于硬盘实际写入量。两次采样后显示平均写入速率。'))));
  }

  /* ---- 运行日志 ---- */
  function drawLogsTab() {
    let category = ctx.viewState.logsCategory || 'all';
    let page = ctx.viewState.logsPage || 1;
    const host = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-4)' } });
    const loadState = h('div');
    let logs;
    let request;
    let loadError = '';
    let terminalView = null;

    function renderLoadState() {
      loadState.hidden = !loadError && Boolean(logs);
      fill(loadState, loadError ? h('div.banner.banner-warning', { role: 'alert' }, loadError)
        : !logs ? h('div.runtime-muted', { role: 'status' }, tr('正在读取日志…')) : null);
    }

    async function load(refresh = false) {
      request?.abort();
      const controller = new AbortController();
      request = controller;
      loadError = '';
      renderLoadState();
      try {
        const result = await Api.getRuntimeLogs(ctx.user, category, page, refresh, controller.signal);
        if (ctx.active && !controller.signal.aborted) {
          logs = result;
          render();
        }
      } catch (error) {
        if (ctx.active && !controller.signal.aborted) {
          loadError = error instanceof Error ? error.message : tr('读取失败');
          renderLoadState();
        }
      } finally {
        if (request === controller) request = undefined;
      }
    }

    function select(nextCategory, nextPage) {
      category = ctx.viewState.logsCategory = nextCategory;
      page = ctx.viewState.logsPage = nextPage;
      logs = undefined;
      loadError = '';
      render();
      void load();
    }

    function terminalMetrics() {
      const info = logs.terminal || {};
      return [['载入窗口', `${info.loaded_items ?? logs.entries.length} / ${info.window_size ?? 300}`], ['标准输出', info.stdout_items ?? 0],
        ['标准错误', info.stderr_items ?? 0], ['快照时间', fmtDateTime(logs.generated_at, { timeOnly: true })]];
    }

    function updateTerminal(view) {
      const entries = logs.entries;
      const info = logs.terminal || {};
      const follow = ctx.viewState.terminalFollow !== false;
      const top = view.initialized ? view.term.scrollTop : ctx.viewState.terminalScrollTop || 0;
      const ids = new Set(entries.map(entry => entry.id));
      for (const [id, node] of view.rows) {
        if (!ids.has(id)) { node.remove(); view.rows.delete(id); }
      }
      entries.forEach((entry, index) => {
        let node = view.rows.get(entry.id);
        if (!node) {
          node = h('div.runtime-terminal-line',
            h('time', fmtDateTime(entry.occurred_at, { timeOnly: true })),
            h('span.badge', entry.stream === 'stderr' ? 'ERR' : 'OUT'),
            // Console output lives in title; detail is its source label.
            h('pre', entry.content ?? entry.title ?? entry.detail ?? ''),
          );
          view.rows.set(entry.id, node);
        }
        if (view.term.children[index] !== node) {
          view.term.insertBefore(node, view.term.children[index] || null);
        }
      });
      view.empty.hidden = entries.length > 0;
      terminalMetrics().forEach(([, value], index) => { view.metrics[index].textContent = String(value); });
      view.followButton.textContent = follow ? tr('跟随最新输出') : '回到最新输出';
      view.retention.textContent = `保留 ${info.retention_seconds ?? 3600} 秒 · 仅当前进程`;
      fill(view.errors, (logs.source_errors || []).map(error =>
        h('div.banner.banner-warning', { role: 'status' }, error)));
      view.initialized = true;
      requestAnimationFrame(() => {
        if (!ctx.active || !view.term.isConnected) return;
        view.term.scrollTop = ctx.viewState.terminalFollow !== false
          ? view.term.scrollHeight : top;
      });
    }

    const render = () => {
      renderLoadState();
      // Keep the terminal and its controls mounted across 2-second snapshots.
      // This preserves selection, scrolling and a stable click target.
      if (category === 'terminal' && logs?.category === 'terminal' && terminalView?.panel.isConnected) {
        updateTerminal(terminalView);
        return;
      }
      const previousTerminal = host.querySelector('.runtime-terminal');
      if (previousTerminal?.isConnected) {
        ctx.viewState.terminalScrollTop = previousTerminal.scrollTop;
        ctx.viewState.terminalFollow = previousTerminal.scrollHeight - previousTerminal.clientHeight - previousTerminal.scrollTop < 28;
      }
      terminalView = null;
      fill(host);
      host.appendChild(h('div', { style: { display: 'flex', alignItems: 'center', gap: 'var(--s-3)', flexWrap: 'wrap' } },
        h('div.segments', ['all', 'backend', 'threads', 'terminal', 'message'].map((k) =>
          h('button.segment' + (k === category ? '.is-active' : ''), {
            onclick: () => select(k, 1),
          }, k === 'all' ? tr('全部') : k === 'backend' ? '后端日志' : k === 'threads' ? '后端线程' : k === 'terminal' ? '终端日志' : '消息日志')),
        ),
        h('div', { style: { flex: '1' } }),
        h('span', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)' } },
          category === 'terminal' ? '每 2 秒刷新' : '每 10 秒刷新'),
        h('button.btn.btn-outline.btn-sm', { onclick: () => { void load(true); } },
          h('span', { html: icon('refresh', 'icon-sm') }), tr('刷新')),
      ));

      /* 分类说明 */
      const hintMap = {
        all: '所有分类的合并视图。',
        backend: '后端业务日志，来自持久化记录。',
        threads: '后端线程活动，来自本进程内存，重启即消失。',
        terminal: '进程标准输出与错误输出的最近快照。',
        message: '外部消息收发记录。',
      };
      host.appendChild(h('div', { style: { fontSize: 'var(--t-xs)', color: 'var(--text-tertiary)', display: 'flex', alignItems: 'center', gap: 'var(--s-2)' } },
        h('span', { html: icon('info', 'icon-sm') }),
        hintMap[category] + ' 这是有界的近期视图，不代表完整历史。',
      ));

      host.appendChild(loadState);
      if (!logs) return;
      const entries = logs.entries;
      if (category !== 'terminal') {
        for (const error of logs.source_errors || []) {
          host.appendChild(h('div.banner.banner-warning', { role: 'status' }, error));
        }
      }
      if (!entries.length && category !== 'terminal') {
        host.appendChild(emptyState({ icon: 'terminal', title: '当前分类暂无记录', desc: '部分日志源可能不可用，或该分类真的为空。' }));
        return;
      }

      const totalPages = logs.pagination.total_pages || 1;
      page = ctx.viewState.logsPage = clamp(page, 1, totalPages);
      const slice = entries;

      /* 终端输出合并视图 */
      if (category === 'terminal') {
        const follow = ctx.viewState.terminalFollow !== false;
        const summary = h('div.runtime-terminal-summary',
          terminalMetrics()
            .map(([label, value]) => h('div.card.card-pad',
              h('div.runtime-muted', label), h('strong', String(value)))),
        );
        host.appendChild(summary);
        const term = h('div.terminal.runtime-terminal', { role: 'region', 'aria-label': '启动终端输出', tabindex: '0' });
        const followButton = h('button.btn.btn-ghost.btn-sm', {
          onclick: () => { ctx.viewState.terminalFollow = true; term.scrollTop = term.scrollHeight; },
        }, follow ? tr('跟随最新输出') : '回到最新输出');
        term.addEventListener('scroll', () => {
          // Removing an old snapshot can dispatch a late scroll event with
          // zero dimensions. It must not overwrite the new window's state.
          if (!ctx.active || !term.isConnected) return;
          ctx.viewState.terminalScrollTop = term.scrollTop;
          ctx.viewState.terminalFollow = term.scrollHeight - term.clientHeight - term.scrollTop < 28;
          followButton.textContent = ctx.viewState.terminalFollow ? tr('跟随最新输出') : '回到最新输出';
        });
        const retention = h('span.runtime-muted');
        const errors = h('div.runtime-terminal-errors');
        const empty = h('div.runtime-muted', { role: 'status' }, tr('暂无终端日志'));
        const panel = h('div.card.runtime-terminal-panel',
          h('div.card-head', h('div.section-title', 'kemo-agent 启动终端'), h('span.badge', tr('只读'))),
          errors,
          empty,
          term,
          h('div.card-head', followButton, retention),
        );
        host.appendChild(panel);
        terminalView = { panel, term, followButton, retention, errors, empty, rows: new Map(), metrics: [...summary.querySelectorAll('strong')] };
        updateTerminal(terminalView);
      } else {
        const list = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-2)' } });
        slice.forEach((e) => {
          const tone = e.status === 'failed' ? 'danger' : e.status === 'success' ? 'success' : e.status === 'warning' ? 'warning' : 'neutral';
          list.appendChild(h('div.runtime-log-card',
            h('div', { style: { color: tone === 'danger' ? 'var(--danger)' : tone === 'success' ? 'var(--success)' : tone === 'warning' ? 'var(--warning)' : 'var(--text-faint)', flex: 'none', marginTop: '1px' } },
              h('span', { html: icon(tone === 'danger' ? 'xCircle' : tone === 'success' ? 'checkCircle' : tone === 'warning' ? 'alertTriangle' : 'info') })),
            h('div', { style: { flex: '1', minWidth: '0' } },
              h('div.runtime-log-title', e.title),
              e.detail ? h('div.runtime-log-detail', e.detail) : null,
              e.category === 'message' ? h('div.runtime-message-exchange',
                messageBody(e, 'inputs', '正文输入', '未记录输入'),
                messageBody(e, 'outputs', '正文输出', '未记录输出'),
              ) : null,
              h('div.runtime-log-meta',
                h('span.badge', e.category),
                h('span', e.source === 'sqlite' ? '持久化记录' : e.source === 'memory' ? '本进程内存' : '实时快照'),
                e.duration_ms ? h('span', fmtDuration(e.duration_ms)) : null,
                e.exit_code ? h('span', 'exit ' + e.exit_code) : null,
                h('span', fmtRelative(e.occurred_at)),
              ),
            ),
            h('button.icon-btn', {
              style: { width: '26px', height: '26px' },
              'aria-label': '复制日志', title: '复制日志',
              onclick: () => {
                const bodies = e.category === 'message'
                  ? ['inputs', 'outputs'].map((direction, index) => {
                    const parts = messageParts(e, direction);
                    return [(index === 0 ? '正文输入' : '正文输出'),
                      parts.length ? parts.map(part => part.content || '（无文本正文）').join('\n\n') : (index === 0 ? '未记录输入' : '未记录输出')].join('\n');
                  }) : [e.content];
                void copyText([e.title, e.detail, ...bodies].filter(Boolean).join('\n'));
              },
            }, h('span', { html: icon('copy', 'icon-sm') })),
          ));
        });
        host.appendChild(list);
      }

      const pager = makePager(page, totalPages, p => select(category, p));
      if (pager) host.appendChild(pager);
    };

    let ticks = 0;
    const timer = setInterval(() => {
      if (document.hidden || request) return;
      if (category === 'terminal' || ++ticks % 5 === 0) void load();
    }, 2_000);
    ctx.refreshLogs = () => load(true);
    closeLogs = () => { clearInterval(timer); request?.abort(); ctx.refreshLogs = undefined; };
    render();
    void load();
    return host;
  }

}

function messageParts(entry, direction) {
  if (Array.isArray(entry[direction])) return entry[direction];
  // A single-sided older API snapshot still renders in an exchange card.
  return entry.direction === (direction === 'inputs' ? 'receive' : 'send')
    ? [{ content: entry.content, kind: entry.kind, status: entry.status }] : [];
}

function messageBody(entry, direction, label, empty) {
  const parts = messageParts(entry, direction);
  return h('section.runtime-message-body', { 'aria-label': label },
    h('span.badge', label),
    parts.length ? parts.map(part => h('div.runtime-message-part',
      part.kind === 'file' ? h('span.badge', '附件') : null,
      part.status === 'failed' ? h('span.badge', tr('失败')) : null,
      h('pre', part.content || '（无文本正文）'),
    )) : h('p.runtime-muted', empty),
  );
}

