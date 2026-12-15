import { t as tr } from '../i18n'
import { h, icon, $$, fill, Overlay } from './shared.js'
import { CRON_TIMEOUT_ERROR, MAX_CRON_TIMEOUT_SECONDS, cronTimeoutMode, cronTimeoutPatch } from '../cronTimeout'
import { CRON_RETRY_NOTICE, cronRetryDraft, cronRetryNumbers, cronRetryPatch } from '../cronRetry'

export const CRON_TYPE_LABEL = { once: '单次', daily: '每日', weekly: '每周', monthly: '每月', recurring: '周期' };

export function openCronDialog(task, { reenable, onSave, onClose }) {
  const isEdit = !!task;
  const model = {
    title: task?.title || '',
    prompt: task?.prompt || '',
    type: task?.type || 'daily',
    time: task?.time || '03:30',
    times: [...(task?.times || [])],
    weekdays: task?.weekdays || [],
    month_days: task?.month_days || [],
    interval_seconds: task?.interval_seconds || 3600,
    next_run_at: !reenable && task?.next_run_at
      ? new Date(new Date(task.next_run_at).getTime() + 8 * 3600 * 1000).toISOString().slice(0, 19)
      : '',
    start_date: task?.start_date || '',
    end_date: task?.end_date || '',
    max_runs: task?.max_runs ?? '',
    timeoutMode: cronTimeoutMode(task),
    timeout: task?.timeout?.toString() || '',
    retry: cronRetryDraft(task),
  };
  const initialRunAt = model.next_run_at;

  const body = h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-4)' } });

  const titleField = h('div.field',
    h('label.field-label', '任务名称', h('span', { style: { color: 'var(--danger)' } }, '*')),
    h('input.input', { 'aria-label': '任务名称', required: true, placeholder: '例如：每日运行日志汇总', value: model.title, oninput: (e) => { model.title = e.target.value; validate(); } }),
  );

  const promptField = h('div.field',
    h('label.field-label', '执行内容', h('span', '*')),
    h('textarea.textarea', { 'aria-label': '执行内容', required: true, rows: 3, placeholder: '定时触发时要执行的自然语言指令…', oninput: (e) => { model.prompt = e.target.value; validate(); } }),
  );
  promptField.querySelector('textarea').value = model.prompt;

  /* 调度类型选择 */
  const typeRow = h('div.field',
    h('label.field-label', '调度类型'),
    h('div.segments', ['once', 'daily', 'weekly', 'monthly', 'recurring'].map((tp) =>
      h('button.segment' + (tp === model.type ? '.is-active' : ''), {
        onclick: (ev) => {
          model.type = tp;
          $$('.segment', ev.currentTarget.parentElement).forEach((x) => x.classList.remove('is-active'));
          ev.currentTarget.classList.add('is-active');
          drawSchedule();
          validate();
        },
      }, CRON_TYPE_LABEL[tp]),
    )),
  );

  const scheduleHost = h('div');
  const errorHost = h('div', { style: { display: 'none' } });
  const saveError = h('div.banner.banner-danger', { role: 'alert', hidden: true });

  function drawSchedule() {
    fill(scheduleHost);
    const fields = [];

    if (model.type === 'once') {
      fields.push(h('div.field',
        h('label.field-label', '执行时刻'),
        h('input.input', { 'aria-label': '执行时刻', type: 'datetime-local', step: '1', value: model.next_run_at, oninput: (e) => { model.next_run_at = e.target.value; validate(); } }),
        h('div.field-hint', '带时区时刻，按北京时间（+08:00）填写。'),
      ));
    }
    if (['daily', 'weekly', 'monthly'].includes(model.type)) {
      fields.push(h('div.field',
        h('label.field-label', '执行时刻'),
        h('div', { style: { display: 'flex', gap: 'var(--s-2)' } },
          (model.times.length ? model.times : [model.time]).map((clock, index) =>
            h('input.input', { 'aria-label': model.times.length ? `执行时刻 ${index + 1}` : '执行时刻',
              type: 'time', step: '60', value: clock, oninput: (e) => {
                if (model.times.length) model.times[index] = e.target.value;
                else model.time = e.target.value;
                validate();
              } }),
          ),
        ),
        h('div.field-hint', '按北京时间填写，精确到分钟。'),
      ));
    }
    if (model.type === 'weekly') {
      fields.push(h('div.field',
        h('label.field-label', '星期'),
        h('div', { style: { display: 'flex', gap: '6px', flexWrap: 'wrap' } },
          [1, 2, 3, 4, 5, 6, 7].map((d) => {
            const on = model.weekdays.includes(d);
            const b = h('button.chip' + (on ? '.is-active' : ''), {
              onclick: () => {
                if (model.weekdays.includes(d)) model.weekdays = model.weekdays.filter((x) => x !== d);
                else model.weekdays = [...model.weekdays, d].sort((a, b2) => a - b2);
                b.classList.toggle('is-active');
                validate();
              },
            }, '周' + '日一二三四五六'[d % 7]);
            return b;
          }),
        ),
        h('div.field-hint', 'weekdays 取值 1–7，必须升序且无重复。'),
      ));
    }
    if (model.type === 'monthly') {
      fields.push(h('div.field',
        h('label.field-label', '日期'),
        h('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(10, 1fr)', gap: '4px' } },
          Array.from({ length: 31 }, (_, i) => i + 1).map((d) => {
            const on = model.month_days.includes(d);
            const b = h('button', {
              style: {
                padding: '4px 0', borderRadius: 'var(--r-xs)', fontSize: 'var(--t-2xs)',
                fontVariantNumeric: 'tabular-nums',
                background: on ? 'var(--accent-soft)' : 'var(--bg-inset)',
                color: on ? 'var(--accent-text)' : 'var(--text-tertiary)',
                border: '1px solid ' + (on ? 'transparent' : 'var(--border-subtle)'),
                fontWeight: on ? '640' : '500',
              },
              onclick: () => {
                if (model.month_days.includes(d)) model.month_days = model.month_days.filter((x) => x !== d);
                else model.month_days = [...model.month_days, d].sort((a, b2) => a - b2);
                b.style.background = model.month_days.includes(d) ? 'var(--accent-soft)' : 'var(--bg-inset)';
                b.style.color = model.month_days.includes(d) ? 'var(--accent-text)' : 'var(--text-tertiary)';
                b.style.border = '1px solid ' + (model.month_days.includes(d) ? 'transparent' : 'var(--border-subtle)');
                validate();
              },
            }, String(d));
            return b;
          }),
        ),
        h('div.field-hint', 'month_days 取值 1–31，升序无重复。'),
      ));
    }
    if (model.type === 'recurring') {
      fields.push(h('div.field',
        h('label.field-label', '间隔（秒）'),
        h('input.input', { type: 'number', min: 60, value: model.interval_seconds, oninput: (e) => { model.interval_seconds = Number(e.target.value); validate(); } }),
        h('div.field-hint', 'Web 层要求整数且 ≥ 60 秒，核心底层更宽但界面按 60 约束。'),
      ));
    }

    if (['daily', 'weekly', 'monthly'].includes(model.type)) {
      fields.push(h('div.form-grid', { style: { gridTemplateColumns: '1fr 1fr' } },
        h('div.field', h('label.field-label', '生效开始日期'), h('input.input', { type: 'date', value: model.start_date, oninput: (e) => { model.start_date = e.target.value; validate(); } })),
        h('div.field', h('label.field-label', '生效结束日期'), h('input.input', { type: 'date', value: model.end_date, oninput: (e) => { model.end_date = e.target.value; validate(); } })),
      ));
    }

    if (model.type !== 'once') fields.push(h('div.field',
      h('label.field-label', '最大执行次数'),
      h('input.input', { type: 'number', min: 1, placeholder: '留空表示不限', value: model.max_runs, oninput: (e) => { model.max_runs = e.target.value; validate(); } }),
      h('div.field-hint', '可空或 ≥1 的整数，不能是布尔值。'),
    ));

    scheduleHost.append(...fields);
  }

  let pending = false;

  function validate() {
    const errs = [];
    if (!model.title.trim()) errs.push('任务名称不能为空');
    if (!model.prompt.trim()) errs.push('执行内容不能为空');
    const terminalOnce = !reenable && task?.type === 'once' && (['completed', 'failed', 'cancelled', 'timed_out'].includes(task.status)
      || task.status === 'paused' && !task.next_run_at);
    if (model.type === 'once' && !model.next_run_at && !terminalOnce) errs.push('请选择执行时刻');
    if (reenable && model.type === 'once' && model.next_run_at
      && new Date(model.next_run_at + '+08:00').getTime() <= Date.now()) errs.push(tr('重新启用单次任务需要未来的执行时刻'));
    if (['daily', 'weekly', 'monthly'].includes(model.type)) {
      const clocks = model.times.length ? model.times : [model.time];
      if (clocks.some(clock => !/^([01]\d|2[0-3]):[0-5]\d$/.test(clock))) errs.push('执行时刻必须是 HH:MM');
      if (new Set(clocks).size !== clocks.length) errs.push('执行时刻不能重复');
    }
    if (model.type === 'weekly' && !model.weekdays.length) errs.push('每周任务必须选择至少一个星期');
    if (model.type === 'monthly' && !model.month_days.length) errs.push('每月任务必须选择至少一个日期');
    if (model.type === 'recurring' && (!Number.isInteger(model.interval_seconds) || model.interval_seconds < 60)) {
      errs.push('间隔必须是 ≥60 的整数秒');
    }
    if (['daily', 'weekly', 'monthly'].includes(model.type) && model.start_date && model.end_date && model.start_date > model.end_date) errs.push('开始日期不能晚于结束日期');
    if (model.type !== 'once' && model.max_runs !== '' && (!Number.isInteger(Number(model.max_runs)) || Number(model.max_runs) < 1)) {
      errs.push('最大执行次数必须是 ≥1 的整数');
    }
    if (cronTimeoutPatch(model.timeoutMode, model.timeout, task) === null) errs.push(tr(CRON_TIMEOUT_ERROR));
    const retry = cronRetryPatch(model.retry, task);
    if (typeof retry === 'string') errs.push(tr(retry));

    if (errs.length) {
      fill(errorHost, h('div.banner.banner-danger',
        h('span', { html: icon('alertCircle') }),
        h('div', errs.map((e) => h('div', e))),
      ));
      errorHost.style.display = 'block';
    } else {
      errorHost.style.display = 'none';
    }
    saveButton.disabled = pending || errs.length > 0;
    return errs.length === 0;
  }

  const timeoutInput = h('div', { hidden: model.timeoutMode !== 'custom' }, h('label.field',
    h('span.field-label', tr('时限秒数')),
    h('input.input', { type: 'number', min: 1, max: MAX_CRON_TIMEOUT_SECONDS, step: 1, value: model.timeout,
      oninput: (e) => { model.timeout = e.target.value; validate(); } }),
  ));
  const timeoutMode = h('select.input', {
    onchange: (e) => {
      model.timeoutMode = e.target.value;
      timeoutInput.hidden = model.timeoutMode !== 'custom';
      validate();
    },
  }, h('option', { value: 'inherit' }, tr('继承全局默认')),
  h('option', { value: 'custom' }, tr('自定义时限')),
  h('option', { value: 'unlimited' }, tr('不限时')));
  timeoutMode.value = model.timeoutMode;
  const retryExtra = h('div', { hidden: Number(model.retry.retry_max_retries) <= 0 });
  const retryInputs = cronRetryNumbers.map(([key, label, min, max], i) => h('label.field',
    h('span.field-label', tr(label)),
    h('input.input', { type: 'number', min, max, step: 1, value: model.retry[key], oninput: e => {
      model.retry[key] = e.target.value;
      if (i === 0) retryExtra.hidden = !(Number(e.target.value) > 0);
      validate();
    } }),
  ));
  const retryTimeout = h('input', { type: 'checkbox', onchange: e => {
    model.retry.retry_on_timeout = e.target.checked; validate();
  } });
  retryTimeout.checked = model.retry.retry_on_timeout;
  retryExtra.append(...retryInputs.slice(1), h('label.field', h('span.field-label', retryTimeout, ' ', tr('超时后重试'))),
    h('div.field-hint', tr(CRON_RETRY_NOTICE)));
  body.append(titleField, promptField, typeRow, scheduleHost,
    h('label.field', h('span.field-label', tr('单次执行时限')), timeoutMode), timeoutInput,
    h('fieldset.field', h('legend.field-label', tr('失败重试')), retryInputs[0], retryExtra), errorHost, saveError);

  const cancel = h('button.btn.btn-ghost', { onclick: () => { if (!pending) modal.close(); } }, tr('取消'));
  const saveLabel = reenable ? tr('保存并启用') : isEdit ? '保存修改' : '创建任务';
  const saveButton = h('button.btn.btn-primary', { onclick: submit }, saveLabel);
  const modal = Overlay.modal({
    title: reenable ? tr('重新排期') : isEdit ? '编辑定时任务' : '创建定时任务',
    sub: isEdit ? task.task_id : '提交后由服务端重算 next_run_at',
    body,
    size: 'lg',
    independent: true,
    canClose: () => !pending,
    onClose,
    foot: [cancel, saveButton],
  });
  const closeButton = modal.overlay.querySelector('.modal-head .icon-btn');
  drawSchedule();
  validate();
  return modal;

  async function submit() {
    if (pending || !validate()) return;
    const payload = { title: model.title.trim(), prompt: model.prompt.trim(), type: model.type };
    if (!isEdit || reenable) payload.status = 'enabled';
    if (model.type === 'once' && model.next_run_at && (!isEdit || reenable || model.next_run_at !== initialRunAt)) {
      payload.next_run_at = model.next_run_at.slice(0, 19) + (model.next_run_at.length === 16 ? ':00' : '') + '+08:00';
    }
    if (['daily','weekly','monthly'].includes(model.type)) {
      if (model.times.length) payload.times = [...model.times].sort(); else payload.time = model.time;
      payload.start_date = model.start_date || null; payload.end_date = model.end_date || null;
    }
    if (model.type === 'weekly') payload.weekdays = model.weekdays;
    if (model.type === 'monthly') payload.month_days = model.month_days;
    if (model.type === 'recurring') payload.interval_seconds = model.interval_seconds;
    if (model.type !== 'once') payload.max_runs = model.max_runs === '' ? null : Number(model.max_runs);
    Object.assign(payload, cronTimeoutPatch(model.timeoutMode, model.timeout, task));
    Object.assign(payload, cronRetryPatch(model.retry, task));

    pending = true;
    body.inert = true;
    saveError.hidden = true;
    closeButton.disabled = cancel.disabled = saveButton.disabled = true;
    saveButton.textContent = tr('正在保存…');
    modal.overlay.setAttribute('aria-busy', 'true');
    try {
      await onSave(payload);
      modal.close();
    } catch (error) {
      saveError.textContent = error instanceof Error ? error.message : tr('保存定时任务失败');
      saveError.hidden = false;
    } finally {
      pending = false;
      body.inert = false;
      closeButton.disabled = cancel.disabled = false;
      saveButton.textContent = saveLabel;
      modal.overlay.removeAttribute('aria-busy');
      validate();
    }
  }
}
