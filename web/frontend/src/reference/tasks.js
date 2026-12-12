import { t as tr } from '../i18n'
import { LIVE_TASKS, h, pageHead, refreshPage, icon, statTile, $$, fill, Current, $, emptyState, makePager, Overlay, mutate, Api, makeSearchBox, statusBadge, fmtRelative, fmtDuration, toast, Store, append, readDetail, fmtDateTime, renderMarkdownWithWidgets } from './shared.js'
import { taskCleanupButton } from './taskCleanup.js'
import { CRON_TYPE_LABEL, openCronDialog } from './cronEditor.js'

export { CRON_TYPE_LABEL, openCronDialog }
/* ============================================================================
   pages/tasks · 任务计划 / 定时任务 / 执行记录
   ========================================================================= */

export function renderTasksPage(ctx) {
  const tabs = [
    { key: 'plans', label: tr('任务计划'), count: LIVE_TASKS.summary.active_plans + LIVE_TASKS.summary.waiting_plans },
    { key: 'cron', label: tr('定时任务'), count: LIVE_TASKS.cron_tasks.length },
    { key: 'exec', label: tr('执行记录'), count: LIVE_TASKS.executions.length },
  ];
  let active = ctx.viewState.tasksTab || ctx.params.tab || 'plans';

  const page = h('div.page', h('div.page-inner.wide'));
  const inner = page.firstElementChild;

  inner.appendChild(pageHead({
    title: tr('任务中枢'),
    desc: '任务计划、定时调度与执行记录是三个独立视图。计划由对话生成后等待确认，执行中约 1.2 秒轮询一次状态。',
    actions: [
      h('button.btn.btn-outline', {
        onclick: () => { void refreshPage(); },
      }, h('span', { html: icon('refresh', 'icon-sm') }), tr('刷新')),
      h('button.btn.btn-primary', {
        onclick: () => openCronDialog(null, ctx),
      }, h('span', { html: icon('plus', 'icon-sm') }), '创建定时任务'),
    ],
  }));

  inner.appendChild(h('div.stat-row',
    statTile(tr('执行中计划'), LIVE_TASKS.summary.active_plans, { icon: 'play', color: 'var(--accent-text)', foot: '正在推进步骤' }),
    statTile(tr('等待计划'), LIVE_TASKS.summary.waiting_plans, { icon: 'clock', foot: '待确认或待开始' }),
    statTile(tr('启用调度'), LIVE_TASKS.summary.enabled_crons, { icon: 'tasks', foot: tr('定时任务') }),
    statTile('已完成计划', LIVE_TASKS.summary.completed_plans, { icon: 'checkCircle', color: 'var(--success)', foot: '历史累计' }),
  ));

  const tabBar = h('div.tabs', tabs.map((t) => h('button.tab' + (t.key === active ? '.is-active' : ''), {
    onclick: (ev) => {
      active = t.key;
      ctx.viewState.tasksTab = active;
      $$('.tab', tabBar).forEach((x) => x.classList.remove('is-active'));
      ev.currentTarget.classList.add('is-active');
      draw();
    },
  }, t.label, h('span.tab-count', String(t.count)))));
  inner.appendChild(tabBar);

  const body = h('div');
  inner.appendChild(body);

  function draw() {
    fill(body);
    if (active === 'plans') body.appendChild(renderPlansView());
    else if (active === 'cron') body.appendChild(renderCronView(ctx));
    else body.appendChild(renderExecutionsView());
  }
  draw();

  ctx.redraw = draw;
  return page;
}

/* ============================ 计划 ============================ */

/** 三个任务视图各自保存搜索/类型/页码；筛选先于六条分页。 */
export function paginateTasks(list, key) {
  const state=Current.viewState[key] ||= {page:1,search:'',kind:'all'};
  const entries=$$('.entry',list), search=$('input[type=search]',list);
  const footer=h('div');list.appendChild(footer);
  const apply=()=>{
    const filtered=entries.filter(el=>(el.dataset.text || '').includes(state.search.toLowerCase()) &&
      (state.kind==='all' || el.dataset.kind===state.kind));
    const total=Math.max(1,Math.ceil(filtered.length/6));
    state.page=Math.min(Math.max(1,state.page),total);
    entries.forEach(el=>el.style.display='none');
    filtered.slice((state.page-1)*6,state.page*6).forEach(el=>el.style.display='');
    fill(footer,
      filtered.length ? h('div.faint',{style:{fontSize:'var(--t-2xs)',padding:'8px 0'}},`共 ${filtered.length} 条 · 每页 6 条`) : emptyState({title:'暂无匹配记录'}),
      makePager(state.page,total,p=>{state.page=p;apply()}));
  };
  if(search) {
    search.value=state.search;
    search.addEventListener('input',()=>{state.search=search.value;state.page=1;apply()});
  }
  $$('.segments .segment',list).forEach((button,i)=>{
    const kind=['all','plan_step','cron'][i];
    button.classList.toggle('is-active',state.kind===kind);
    button.addEventListener('click',()=>{state.kind=kind;state.page=1;apply()});
  });
  apply();
}

export function openPlanEditor(plan) {
  const title=h('input.input',{value:plan.title,'aria-label':'计划标题'});
  const description=h('textarea.textarea',{rows:3,value:plan.description,'aria-label':'计划描述'});
  const steps=h('textarea.textarea.mono',{rows:12,'aria-label':'步骤修改 JSON',
    placeholder:'可选：[{"step_id":"s1","title":"新标题","tool_arguments":{}}]'});
  const error=h('div.banner.banner-danger',{role:'alert',style:{display:'none'}});
  const context=Current;
  const modal=Overlay.modal({title:'修正任务计划',sub:`${plan.plan_id} · revision ${plan.revision}`,size:'lg',
    body:h('div.form-grid',
      h('div.field',h('label.field-label','标题'),title),
      h('div.field',h('label.field-label',tr('描述')),description),
      h('div.field',h('label.field-label','步骤补丁（可选 JSON 数组）'),steps),
      h('div.field-hint','提交携带原修订号与计划自己的会话/来源，冲突不会覆盖新版本。'),error),
    foot:[h('button.btn.btn-ghost',{onclick:()=>modal.close()},tr('取消')),
      h('button.btn.btn-primary',{onclick:async()=>{
        if(!context.active)return;
        try {
          if(!title.value.trim())throw new Error('标题不能为空');
          const changes={revision:plan.revision,title:title.value.trim(),description:description.value};
          if(steps.value.trim()){
            changes.steps=JSON.parse(steps.value);
            if(!Array.isArray(changes.steps))throw new Error('步骤修改必须是 JSON 数组');
          }
          await mutate(()=>Api.editPlan(context.user,plan.plan_id,changes,plan.session_id,plan.source || 'web'),'计划修改已保存',()=>modal.close());
        } catch(cause){error.textContent=cause.message || 'JSON 格式错误';error.style.display=''}
      }},'保存修正')]});
}

export function renderPlansView() {
  let selectedId = Current.viewState.planId || LIVE_TASKS.plans[0]?.plan_id;
  const wrap = h('div.split.task-hub-split');
  const listCol = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-3)' } });
  const detailCol = h('div');

  const drawList = () => {
    fill(listCol);
    const search = makeSearchBox({
      placeholder: '搜索计划标题或 ID…',
      onInput: (v) => {
        const q = v.toLowerCase();
        $$('.entry', listCol).forEach((el) => {
          el.style.display = el.dataset.text.includes(q) ? '' : 'none';
        });
      },
    });
    listCol.appendChild(h('div.toolbar.task-cleanup-toolbar', search, taskCleanupButton('plans')));
    LIVE_TASKS.plans.forEach((p) => {
      const el = h('div.entry' + (p.plan_id === selectedId ? '.is-active' : ''), {
        onclick: () => { selectedId = p.plan_id; Current.viewState.planId = selectedId; drawList(); drawDetail(); },
        dataset: { text: (p.title + p.plan_id).toLowerCase() },
      },
        h('div.entry-icon' + (p.status === 'running' ? '.accent' : p.status === 'failed' ? '.warning' : p.status === 'completed' ? '.success' : ''), {
          style: { width: '30px', height: '30px' },
        }, h('span', { html: icon('tasks', 'icon-sm') })),
        h('div', { style: { flex: '1', minWidth: '0' } },
          h('div.entry-title', p.title),
          h('div.entry-meta',
            statusBadge(p.status),
            h('span.mono', p.plan_id),
            h('span', { style: { fontWeight: '600', color: 'var(--text-secondary)' } }, `${p.progress.completed}/${p.progress.total}`),
            h('span', fmtRelative(p.updated_at)),
          ),
        ),
      );
      listCol.appendChild(el);
    });
    paginateTasks(listCol, 'plans');
  };

  const drawDetail = () => {
    fill(detailCol);
    const p = LIVE_TASKS.plans.find((x) => x.plan_id === selectedId);
    if (!p) { detailCol.appendChild(emptyState({ title: '选择一条计划', desc: '点击左侧计划查看步骤、依赖与修订历史。', icon: 'tasks' })); return; }

    const panel = h('div.editor-panel');

    panel.appendChild(h('div.editor-head',
      h('div', { style: { flex: '1', minWidth: '0' } },
        h('div.editor-title', p.title),
        h('div', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)', marginTop: '2px' } },
          `${p.plan_id} · revision ${p.revision} · ${p.session_id}`),
      ),
      statusBadge(p.status),
    ));

    const body = h('div.editor-body');
    body.appendChild(h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-4)' } },
      p.description ? h('div.task-detail-description', renderMarkdownWithWidgets(p.description)) : null,
      h('div.progress-track', h('div.progress-fill', { style: { width: p.progress.percent + '%' } })),
      h('div', { style: { display: 'flex', justifyContent: 'space-between', fontSize: 'var(--t-xs)', color: 'var(--text-tertiary)' } },
        h('span', { class: 'tnum' }, `${p.progress.completed} / ${p.progress.total} 步 · ${p.progress.percent}%`),
        h('span', p.auto_accept ? '自动批准已开启' : '需要确认'),
      ),
      p.reminder ? h('div.banner.banner-info',
        h('span', { html: icon('bell') }),
        h('div', h('div', { style: { fontWeight: '600' } }, '执行提醒'), renderMarkdownWithWidgets(p.reminder)),
      ) : null,
      h('div',
        h('div.section-title', { style: { marginBottom: 'var(--s-3)' } },
          h('span', { html: icon('list', 'icon-sm') }), '步骤'),
        h('div.plan-steps', { style: { border: '1px solid var(--border-subtle)', borderRadius: 'var(--r-md)' } },
          p.steps.map((s, i) => {
            const cls = s.status === 'completed' ? '.is-done' : s.status === 'running' ? '.is-running' : s.status === 'failed' ? '.is-failed' : '';
            return h('div.plan-step' + cls,
              h('div.plan-step-num', s.status === 'completed' ? h('span', { html: icon('check', 'icon-sm') }) : String(i + 1)),
              h('div.plan-step-main',
                h('div.plan-step-title', s.title),
                s.description ? h('div.plan-step-desc', renderMarkdownWithWidgets(s.description)) : null,
                h('div.plan-step-meta',
                  s.tool_name ? h('span.skill-code', s.tool_name) : null,
                  s.critical ? h('span.badge.badge-warning', '关键') : null,
                  s.depends_on && s.depends_on.length ? h('span.step-deps', '依赖 ', s.depends_on.map((d) => h('span.dep-chip', d))) : null,
                  s.started_at && s.finished_at ? h('span.faint', fmtDuration(new Date(s.finished_at) - new Date(s.started_at))) : null,
                ),
                s.error ? h('div.plan-step-error', s.error) : null,
              ),
            );
          }),
        ),
      ),
    ));
    panel.appendChild(body);

    const failed = p.steps.find((s) => s.status === 'failed');
    panel.appendChild(h('div.editor-foot', { style: { flexWrap: 'wrap' } },
      h('button.btn.btn-ghost.btn-sm', {
        onclick: () => openRevisionsDialog(p),
      }, h('span', { html: icon('history', 'icon-sm') }), '历史版本'),
      p.status !== 'running' ? h('button.btn.btn-ghost.btn-sm', {onclick:()=>openPlanEditor(p)}, h('span',{html:icon('edit','icon-sm')}), '修正计划') : null,
      ['pending','approved','paused','failed'].includes(p.status) ? h('button.btn.btn-outline.btn-sm', {
        disabled: Current.running || (p.source || 'web')!=='web',
        onclick:()=>void Current.navigatePlan(p).catch(error=>toast(error.message,{kind:'error'})),
      }, h('span',{html:icon('play','icon-sm')}), '进入对话执行') : null,
      h('div', { style: { flex: '1' } }),
      failed ? h('button.btn.btn-outline.btn-sm', {
        onclick: () => { void mutate(() => Api.retryPlanStep(Store.user, p.plan_id, failed.step_id, p.revision, p.session_id, p.source), '步骤已重试'); },
      }, h('span', { html: icon('rotateCcw', 'icon-sm') }), '重试步骤') : null,
      p.status === 'running' ? h('button.btn.btn-outline.btn-sm', {
        onclick: () => mutate(() => Api.commandPlan(Store.user, p.plan_id, 'pause', p.session_id, p.source), '计划已暂停'),
      }, h('span', { html: icon('pause', 'icon-sm') }), tr('暂停')) : null,
      ['running','pending','approved','paused'].includes(p.status) ? h('button.btn.btn-danger.btn-sm',{onclick:async()=>{
        const ok=await Overlay.confirm({title:'取消任务计划',description:'未执行的步骤将不再继续；已完成的记录保留。',detail:p.plan_id,confirmLabel:'确认取消',tone:'danger'});
        if(ok)await mutate(()=>Api.commandPlan(Store.user,p.plan_id,'cancel',p.session_id,p.source),'计划已取消');
      }},'取消计划') : null,
      p.status !== 'running' ? h('button.btn.btn-danger.btn-sm', {
        onclick: async () => {
          const ok = await Overlay.confirm({
            title: '删除该计划', description: '删除后步骤与执行记录仍会保留在执行记录视图中。',
            detail: p.plan_id, confirmLabel: '删除计划', tone: 'danger',
          });
          if (ok) await mutate(() => Api.deletePlan(Store.user, p.plan_id, p.session_id, p.source), '计划已删除');
        },
      }, h('span', { html: icon('trash', 'icon-sm') }), tr('删除')) : null,
    ));

    detailCol.appendChild(panel);
  };

  drawList();
  drawDetail();
  wrap.append(listCol, detailCol);
  return wrap;
}

export function openRevisionsDialog(plan) {
  return readDetail(() => Api.getPlanRevisions(Store.user, plan.plan_id, plan.session_id, plan.source), data => {
    let selected = data.revisions[0];
    const list = h('div.list');
    const snap = h('div');
    const draw = () => {
      if (!selected) { fill(snap, emptyState({title: '暂无修订历史'})); return; }
      const revision = selected.revision;
      void readDetail(() => Api.getPlanRevision(Store.user, plan.plan_id, revision, plan.session_id, plan.source), result => {
        if (selected.revision !== revision) return;
        fill(snap, h('div.doc-content', renderMarkdownWithWidgets('```json\n' + JSON.stringify(result.plan, null, 2) + '\n```', { readOnly: true })),
          h('button.btn.btn-outline', {disabled: plan.status === 'running' || revision === plan.revision,
            onclick: async () => {
              const ok = await Overlay.confirm({title:'回滚计划版本',description:'创建新的修订并恢复该快照，正在执行的计划不可回滚。',detail:`revision ${revision}`});
              if (ok) await mutate(() => Api.rollbackPlan(Store.user, plan.plan_id, revision, plan.revision, plan.session_id, plan.source), '计划已回滚');
            }}, '回滚到此版本'));
      });
    };
    data.revisions.forEach(rev => list.appendChild(h('button.list-row', {onclick:()=>{selected=rev;draw();}}, `revision ${rev.revision} · ${rev.note || ''}`)));
    Overlay.modal({title:'计划修订历史',sub:plan.plan_id,size:'lg',body:h('div.split',list,snap)});
    draw();
  });
}

/* ============================ 定时任务 ============================ */

const nextCronTime = task => task.status === 'retry_wait' ? task.retry_at : task.next_run_at;
const beijingTime = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'short',
});
const retrySchedule = task => tr('第 {count} 次重试，预计 {time} 执行', {
  count: (task.retry_attempts ?? 0) + 1, time: beijingTime.format(new Date(task.retry_at)),
});

function cronAttemptRows(attempts) {
  return h('ol', attempts.map(attempt => h('li',
    attempt.run_attempt ? tr('第 {count} 次执行', { count: attempt.run_attempt }) : null,
    ' ', statusBadge(attempt.attempt_status || attempt.status), ' ', fmtDateTime(attempt.executed_at ?? attempt.updated_at),
    attempt.failure_category && h('code', ' ', attempt.failure_category,
      attempt.failure_code ? ' / ' + attempt.failure_code : ''),
    attempt.next_retry_at && h('div.faint', tr('下次重试'), ' ', beijingTime.format(new Date(attempt.next_retry_at))),
  )));
}

export function renderCronView(ctx) {
  let selectedId = ctx.viewState.cronId || LIVE_TASKS.cron_tasks[0]?.task_id;
  const details = new Map(), pending = new Set();
  const wrap = h('div.split.task-hub-split');
  const listCol = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-3)' } });
  const detailCol = h('div');

  const drawList = () => {
    fill(listCol);
    listCol.appendChild(h('div.toolbar.task-cleanup-toolbar',
      makeSearchBox({ placeholder: '搜索定时任务…', onInput: (v) => {
        const q = v.toLowerCase();
        $$('.entry', listCol).forEach((el) => { el.style.display = el.dataset.text.includes(q) ? '' : 'none'; });
      } }),
      taskCleanupButton('crons'),
    ));
    // 按下次执行时间排序；空的排到最后
    const sorted = LIVE_TASKS.cron_tasks.slice().sort((a, b) => {
      const left = nextCronTime(a), right = nextCronTime(b);
      if (!left || !right) return Number(!left) - Number(!right);
      return new Date(left) - new Date(right);
    });

    sorted.forEach((t) => {
      const el = h('div.entry' + (t.task_id === selectedId ? '.is-active' : ''), {
        onclick: () => { selectedId = t.task_id; ctx.viewState.cronId = selectedId; drawList(); drawDetail(); },
        dataset: { text: (t.title + t.task_id).toLowerCase() },
      },
        h('div.entry-icon' + (t.status === 'enabled' ? '.success' : ['failed', 'timed_out'].includes(t.status) ? '.warning' : ''), {
          style: { width: '30px', height: '30px' },
        }, h('span', { html: icon('clock', 'icon-sm') })),
        h('div', { style: { flex: '1', minWidth: '0' } },
          h('div.entry-title', t.title),
          h('div.entry-meta',
            statusBadge(t.status),
            t.last_failure?.retry_exhausted && h('span.badge.badge-danger', tr('重试耗尽')),
            h('span.badge.badge-outline', CRON_TYPE_LABEL[t.type] || t.type),
            !t.user_defined ? h('span.badge', '系统维护') : null,
            h('span', t.status === 'retry_wait' && t.retry_at ? retrySchedule(t)
              : t.next_run_at ? '下次 ' + fmtRelative(t.next_run_at).replace('后', '') : '无下次执行'),
          ),
        ),
      );
      listCol.appendChild(el);
    });
    paginateTasks(listCol, 'cron');
  };

  const drawDetail = () => {
    fill(detailCol);
    const summary = LIVE_TASKS.cron_tasks.find((x) => x.task_id === selectedId);
    const detail = details.get(selectedId);
    const t = summary && {...summary, prompt: detail?.prompt, occurrences: detail?.occurrences};
    if (!t) { detailCol.appendChild(emptyState({ title: '选择一条定时任务', icon: 'clock' })); return; }
    if (t.user_defined && !details.has(selectedId) && !pending.has(selectedId)) {
      const id=selectedId; pending.add(id);
      void readDetail(() => Api.getCron(Store.user, id), result => {
        details.set(id, result.cron_task);
        if (ctx.active && selectedId === id) drawDetail();
      }).finally(() => pending.delete(id));
    }

    const schedule = (() => {
      if (t.type === 'once') return fmtDateTime(t.next_run_at);
      const clocks = t.times?.join('、') || t.time || '';
      if (t.type === 'weekly') return `每周 ${(t.weekdays || []).map((d) => '日一二三四五六'[d % 7]).join('、')} ${clocks}`;
      if (t.type === 'monthly') return `每月 ${(t.month_days || []).join('、')} 日 ${clocks}`;
      if (t.type === 'recurring') return `每 ${Math.round((t.interval_seconds || 0) / 60)} 分钟`;
      return `每日 ${clocks}`;
    })();

    const panel = h('div.editor-panel');
    panel.appendChild(h('div.editor-head',
      h('div', { style: { flex: '1', minWidth: '0' } },
        h('div.editor-title', t.title),
        h('div', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)', marginTop: '2px' } }, t.task_id),
      ),
      statusBadge(t.status),
    ));

    panel.appendChild(h('div.editor-body',
      h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-4)' } },
        h('div.desc-list',
          h('div.desc-row', h('span.desc-key', '调度'), h('span.desc-val', schedule)),
          h('div.desc-row', h('span.desc-key', '任务类型'), h('span.desc-val', CRON_TYPE_LABEL[t.type] || t.type)),
          h('div.desc-row', h('span.desc-key', '下次执行'), h('span.desc-val',
            t.status === 'retry_wait' && t.retry_at ? retrySchedule(t) : t.next_run_at ? fmtDateTime(t.next_run_at) : '—')),
          h('div.desc-row', h('span.desc-key', '上次执行'), h('span.desc-val', t.latest_run_at ? fmtDateTime(t.latest_run_at) : '—')),
          t.user_defined && h('div.desc-row', h('span.desc-key', tr('单次执行时限')),
            h('span.desc-val', t.no_timeout ? tr('不限时') : t.timeout ? `${t.timeout} 秒` : tr('继承全局默认'))),
          t.user_defined && h('div.desc-row', h('span.desc-key', tr('失败重试')),
            h('span.desc-val', `${t.retry_attempts ?? 0} / ${t.retry_max_retries ?? 0}`,
              t.last_failure?.retry_exhausted && h('span.badge.badge-danger', tr('重试耗尽')))),
          t.last_failure && h('div.desc-row', h('span.desc-key', tr('最近失败类别')),
            h('code.desc-val', [t.last_failure.category, t.last_failure.code].filter(Boolean).join(' / '))),
          h('div.desc-row', h('span.desc-key', '上次状态'), h('span.desc-val', statusBadge(t.last_state))),
          t.last_stop_reason && h('div.desc-row', h('span.desc-key', tr('上次停止原因')),
            h('span.desc-val', tr(({ timeout: '执行超时', cancelled: '已取消',
              interrupted_pending_confirmation: '中断，待确认' })[t.last_stop_reason] ?? t.last_stop_reason))),
          h('div.desc-row', h('span.desc-key', tr('来源')), h('span.desc-val', t.user_defined ? '用户创建' : '系统维护（不可编辑）')),
          h('div.desc-row', h('span.desc-key', tr('创建时间')), h('span.desc-val', fmtDateTime(t.created_at))),
        ),
        h('div',
          h('div.doc-label', { style: { marginBottom: '6px' } }, '执行内容'),
          t.user_defined
            ? h('div.doc-content.task-cron-preview', details.has(selectedId)
              ? renderMarkdownWithWidgets(t.prompt || '（无 prompt）', { readOnly: true })
              : '正在读取任务详情；失败时可点击编辑重试。')
            : h('div.banner.banner-info',
              h('span', { html: icon('shield') }),
              h('div', '系统维护任务不通过网页回显内部 prompt，仅展示摘要信息。'),
            ),
        ),
        t.occurrences?.length ? h('div',
          h('div.doc-label', tr('按计划触发分组的执行记录')),
          t.occurrences.map(group => {
            const key = group.occurrence_id || group.attempts[0]?.id;
            const expanded = ctx.viewState.openCronOccurrence === key;
            const item = h('details',
              h('summary', fmtDateTime(group.latest_at), ' · ', tr('{count} 次执行', { count: group.attempts.length })),
              cronAttemptRows(group.attempts),
            );
            item.open = expanded;
            item.addEventListener('toggle', () => {
              if (!ctx.active || !item.isConnected) return;
              if (item.open) ctx.viewState.openCronOccurrence = key;
              else if (ctx.viewState.openCronOccurrence === key) ctx.viewState.openCronOccurrence = undefined;
            });
            return item;
          }),
        ) : null,
      ),
    ));

    panel.appendChild(h('div.editor-foot', { style: { flexWrap: 'wrap' } },
      t.user_defined && t.status !== 'running'
        ? h('button.btn.btn-ghost.btn-sm', { onclick: () => readDetail(() => Api.getCron(Store.user, t.task_id), result => openCronDialog(result.cron_task, ctx)) },
          h('span', { html: icon('edit', 'icon-sm') }), tr('编辑'))
        : null,
      t.user_defined && (['failed', 'timed_out', 'cancelled'].includes(t.status) ||
        t.type === 'once' && t.status === 'completed') ? h('button.btn.btn-outline.btn-sm', {
        onclick: () => {
          if (t.type === 'once') {
            return readDetail(() => Api.getCron(Store.user, t.task_id), result => openCronDialog(result.cron_task, ctx, true));
          }
          return mutate(() => Api.updateCron(Store.user, t.task_id, {status:'enabled'}), '任务已重新启用');
        },
      }, h('span', { html: icon('rotateCcw', 'icon-sm') }), t.type === 'once' ? tr('重新排期') : tr('重新启用')) : null,
      ['enabled', 'retry_wait'].includes(t.status) ? h('button.btn.btn-outline.btn-sm', {
        onclick: () => mutate(() => Api.updateCron(Store.user, t.task_id, {status:'paused'}), '定时任务已暂停'),
      }, h('span', { html: icon('pause', 'icon-sm') }), tr('暂停')) : null,
      t.status === 'paused' ? h('button.btn.btn-outline.btn-sm', {
        onclick: () => {
          if (t.type === 'once' && (!t.next_run_at || new Date(t.next_run_at).getTime() <= Date.now())) {
            return readDetail(() => Api.getCron(Store.user, t.task_id), result => openCronDialog(result.cron_task, ctx, true));
          }
          return mutate(() => Api.updateCron(Store.user, t.task_id, {status:'enabled'}), '定时任务已恢复');
        },
      }, h('span', { html: icon('play', 'icon-sm') }), tr('恢复')) : null,
      t.user_defined && ['running', 'retry_wait'].includes(t.status) && h('button.btn.btn-outline.btn-sm', {
        onclick: async () => {
          const ok = await Overlay.confirm({ title: tr('取消定时任务'), detail: t.title,
            confirmLabel: tr('取消定时任务'), tone: 'danger' });
          if (ok) await mutate(async () => {
            const result = await Api.updateCron(Store.user, t.task_id, { status: 'cancelled' });
            toast(tr(result.cancellation_requested ? '已请求取消，等待执行退出。' : '定时任务已取消。'), { kind: 'success' });
          });
        },
      }, tr('取消定时任务')),
      h('div', { style: { flex: '1' } }),
      t.status !== 'running' && h('button.btn.btn-danger.btn-sm', {
        onclick: async () => {
          const ok = await Overlay.confirm({
            title: '删除定时任务',
            description: '删除任务定义不会删除已有的执行记录，执行日志是只读保存的。',
            detail: t.task_id, confirmLabel: '删除任务', tone: 'danger',
          });
          if (ok) await mutate(() => Api.deleteCron(Store.user, t.task_id), '定时任务已删除');
        },
      }, h('span', { html: icon('trash', 'icon-sm') }), tr('删除')),
    ));

    detailCol.appendChild(panel);
  };

  drawList();
  drawDetail();
  wrap.append(listCol, detailCol);
  return wrap;
}

/** 创建 / 编辑定时任务对话框 */
/* ============================ 执行记录 ============================ */

export function renderExecutionsView() {
  const groups = new Map();
  for (const record of LIVE_TASKS.executions.slice().sort((a, b) => new Date(b.updated_at) - new Date(a.updated_at))) {
    const key = record.kind === 'cron' && record.occurrence_id
      ? `cron:${record.task_id}:${record.occurrence_id}` : record.record_id;
    if (groups.has(key)) groups.get(key).push(record);
    else groups.set(key, [record]);
  }
  let selectedId = [...groups].find(([, rows]) => rows.some(row => row.record_id === Current.viewState.executionId))?.[0]
    ?? groups.keys().next().value;
  const wrap = h('div.split.task-hub-split');
  const listCol = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-2)' } });
  const detailCol = h('div');

  const drawList = () => {
    fill(listCol);
    listCol.appendChild(h('div.toolbar.task-cleanup-toolbar',
      makeSearchBox({ placeholder: '搜索执行记录…', onInput: (v) => {
        const q = v.toLowerCase();
        $$('.entry', listCol).forEach((el) => { el.style.display = el.dataset.text.includes(q) ? '' : 'none'; });
      } }),
      h('div.spacer'),
      taskCleanupButton('executions'),
      h('div.segments',
        ['all', 'plan_step', 'cron'].map((k) => h('button.segment' + (k === 'all' ? '.is-active' : ''), {
          onclick: (ev) => {
            $$('.segment', ev.currentTarget.parentElement).forEach((x) => x.classList.remove('is-active'));
            ev.currentTarget.classList.add('is-active');
            $$('.entry', listCol).forEach((el) => {
              el.style.display = (k === 'all' || el.dataset.kind === k) ? '' : 'none';
            });
          },
        }, k === 'all' ? tr('全部') : k === 'plan_step' ? '计划步骤' : '调度')),
      ),
    ));

    for (const [key, rows] of groups) {
      const ex = rows[0];
      const el = h('div.entry' + (key === selectedId ? '.is-active' : ''), {
        onclick: () => { selectedId = key; Current.viewState.executionId = ex.record_id; drawList(); drawDetail(); },
        dataset: { text: (ex.title + ex.task_id).toLowerCase(), kind: ex.kind },
      },
        h('div.entry-icon' + (ex.status === 'completed' ? '.success' : ex.status === 'failed' ? '.warning' : ''), {
          style: { width: '28px', height: '28px' },
        }, h('span', { html: icon(ex.kind === 'cron' ? 'clock' : 'play', 'icon-sm') })),
        h('div', { style: { flex: '1', minWidth: '0' } },
          h('div.entry-title', ex.title),
          h('div.entry-meta',
            statusBadge(ex.status),
            h('span', ex.kind === 'cron' ? '定时调度' : '计划步骤'),
            rows.length > 1 ? h('span', tr('{count} 次执行', { count: rows.length })) : null,
            ex.duration_ms ? h('span', fmtDuration(ex.duration_ms)) : null,
            h('span', fmtRelative(ex.updated_at)),
          ),
        ),
      );
      listCol.appendChild(el);
    }
    paginateTasks(listCol, 'executions');
  };

  const drawDetail = () => {
    fill(detailCol);
    const attempts = groups.get(selectedId);
    const ex = attempts?.[0];
    if (!ex) { detailCol.appendChild(emptyState({ title: '选择一条执行记录', desc: '点击左侧记录查看只读详情。', icon: 'list' })); return; }

    detailCol.appendChild(h('div.editor-panel',
      h('div.editor-head',
        h('div.editor-title', ex.title),
        statusBadge(ex.status),
      ),
      h('div.editor-body',
        h('div.desc-list',
          h('div.desc-row', h('span.desc-key', '记录类型'), h('span.desc-val', ex.kind === 'cron' ? '定时任务执行' : '计划步骤执行')),
          h('div.desc-row', h('span.desc-key', '任务 ID'), h('span.desc-val.mono', ex.task_id)),
          h('div.desc-row', h('span.desc-key', tr('状态')), h('span.desc-val', statusBadge(ex.status))),
          h('div.desc-row', h('span.desc-key', tr('耗时')), h('span.desc-val', ex.duration_ms ? fmtDuration(ex.duration_ms) : '—')),
          h('div.desc-row', h('span.desc-key', '执行时间'), h('span.desc-val', fmtDateTime(ex.updated_at))),
          h('div.desc-row', h('span.desc-key', '记录来源'), h('span.desc-val', ex.user_defined ? '用户创建' : '系统维护')),
        ),
        ex.occurrence_id ? h('div', { style: { marginTop: 'var(--s-4)' } },
          h('div.doc-label', tr('按计划触发分组的执行记录')),
          cronAttemptRows(attempts.slice().sort((a, b) => a.run_attempt - b.run_attempt)),
        ) : null,
        ex.error && !ex.occurrence_id ? h('div', { style: { marginTop: 'var(--s-4)' } },
          h('div.doc-label', { style: { marginBottom: '6px' } }, '错误信息'),
          h('div.tool-pre.is-error', typeof ex.error === 'string' ? ex.error : JSON.stringify(ex.error,null,2)),
        ) : null,
        ex.result ? h('div', { style: { marginTop: 'var(--s-4)' } },
          h('div.doc-label', { style: { marginBottom: '6px' } }, '结果摘要'),
          h('div.doc-content', renderMarkdownWithWidgets(typeof ex.result === 'string' ? ex.result : '```json\n' + JSON.stringify(ex.result, null, 2) + '\n```', { readOnly: true })),
        ) : null,
      ),
      h('div.editor-foot',
        h('span', { style: { fontSize: 'var(--t-2xs)', color: 'var(--text-faint)', flex: '1' } },
          '详情只读；可清理已完成的列表记录，原始日志和计划步骤结果保留。'),
      ),
    ));
  };

  drawList();
  drawDetail();
  wrap.append(listCol, detailCol);
  return wrap;
}


