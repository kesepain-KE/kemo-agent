import { t as tr } from '../i18n'
import { Api, Overlay, fill, h, icon, toast } from './shared.js'

export function openMemoryReview(ctx, items) {
  const abort = new AbortController();
  const { signal } = abort;
  const status = h('p.memory-source-note', { role: 'status' });
  const error = h('p.memory-source-note.memory-review-error', { role: 'alert', tabIndex: -1 });
  const home = h('div.memory-review');
  const detail = h('div.memory-review', { hidden: true });
  const body = h('div.memory-review', status, error, home, detail);
  const dialog = Overlay.modal({ title: tr('记忆整理'), size: 'lg', body, onClose: () => abort.abort() });
  let busy = false;
  let returnFocus;

  function showError(message) {
    fill(error, message);
    error.focus();
  }

  async function request(button, work, render, message = '正在读取…') {
    if (busy || !ctx.active || signal.aborted) return;
    busy = true;
    if (button) button.disabled = true;
    body.setAttribute('aria-busy', 'true');
    fill(error);
    fill(status, tr(message));
    let result;
    try {
      result = await work();
    } catch (cause) {
      if (ctx.active && !signal.aborted) {
        showError(cause instanceof Error ? cause.message : tr('操作失败'));
      }
      return;
    } finally {
      busy = false;
      if (button) button.disabled = false;
      body.removeAttribute('aria-busy');
      fill(status);
    }
    if (ctx.active) render(result);
  }

  const btn = (label, onclick, style = 'outline', glyph) => h('button.btn.btn-' + style, { type: 'button', onclick },
    glyph ? h('span', { html: icon(glyph, 'icon-sm'), 'aria-hidden': 'true' }) : null, tr(label));
  const field = (label, control) => h('label.field', h('span.field-label', tr(label)), control);
  const labels = new Map(items.map(item => [item.memory_ref, item.preview]));
  const picker = label => h('select.select', { 'aria-label': tr(label) },
    h('option', { value: '' }, tr('请选择')),
    items.map(item => h('option', { value: item.memory_ref }, item.preview.slice(0, 52) + ' · ' + item.memory_ref)));
  const older = picker('旧事实所在记忆');
  const newer = picker('新事实所在记忆');
  const compare = btn('预览事实对照', () => {
    if (!older.value || !newer.value || older.value === newer.value) {
      showError(tr('请选择两条不同的记忆。'));
      return;
    }
    preview(compare, older.value, newer.value, 'replacement');
  }, 'primary');
  const reportHost = h('div.memory-review');
  const scan = btn('扫描重复项', () => request(scan, () => Api.scanMemoryDuplicates(ctx.user), drawReport, '正在扫描重复项…'),
    'outline', 'refresh');
  fill(home,
    h('section.memory-review', { 'aria-label': tr('事实对照') },
      h('h3', tr('事实对照')),
      h('div.memory-review-grid', field('旧事实所在记忆', older), field('新事实所在记忆', newer)),
      h('div.memory-review-actions', compare)),
    h('section.memory-review.memory-review-duplicates', { 'aria-label': tr('重复候选') },
      h('div.memory-review-heading', h('h3', tr('重复候选')), scan), reportHost));

  function drawReport(report) {
    if (signal.aborted) return;
    fill(reportHost,
      report.archive_pending ? h('p.memory-source-note', tr('待重试的归档导出：') + report.archive_pending) : null,
      report.scanned_at ? h('p.memory-source-note', tr('最近扫描：') + new Date(report.scanned_at).toLocaleString()) : null,
      !report.pairs.length ? h('p.memory-source-note', tr(report.scanned_at ? '本次未发现可合并的重复项。' : '暂无有效的扫描结果。')) : null,
      report.pairs.length ? h('ul.memory-review-list', report.pairs.map(pair => {
        const inspect = btn('查看合并对照', () => preview(inspect, pair.keep_ref, pair.duplicate_ref, 'merge'));
        return h('li',
          h('div', h('strong', labels.get(pair.keep_ref)?.slice(0, 80) || pair.keep_ref),
            h('small', tr('保留：') + pair.keep_ref),
            h('small', tr('待归档：') + pair.duplicate_ref)),
          inspect);
      })) : null,
      report.more ? h('p.memory-source-note', tr('还有更多候选；处理这一批后可重新扫描。')) : null);
  }

  function preview(button, left, right, mode) {
    returnFocus = button;
    return request(button, () => Api.getMemoryComparison(ctx.user, left, right, signal),
      result => { if (!signal.aborted) drawComparison(result, mode); });
  }

  function sideView(side, title, evidenceName) {
    const evidence = evidenceName ? side.evidence.map(card =>
      h('label.memory-review-evidence',
        h('input', { type: 'radio', name: evidenceName, value: card.card_id }),
        h('span', h('small', new Date(card.created_at).toLocaleString()), h('span.memory-review-text', card.content)))) : [];
    return h('section.memory-review-side',
      h('h3', tr(title)),
      h('small', side.memory_ref + ' · ' + side.domain + (side.active ? '' : ' · ' + tr('已失效'))),
      h('div.memory-review-text.memory-review-fragment', side.content),
      evidenceName ? h('fieldset.memory-review-raw', h('legend', tr('用户原话')),
        evidence.length ? evidence : h('p.memory-source-note', tr('没有可用的已登记用户原话。'))) : null);
  }

  function drawComparison(view, mode) {
    home.hidden = true;
    detail.hidden = false;
    const merge = mode === 'merge';
    const pair = { older_ref: view.older.memory_ref, newer_ref: view.newer.memory_ref, snapshot: view.snapshot };
    const back = btn('返回整理', () => {
      if (busy) return;
      fill(error);
      fill(detail);
      detail.hidden = true;
      home.hidden = false;
      returnFocus?.focus();
    }, 'ghost');
    const panels = h('div.memory-review-grid',
      sideView(view.older, merge ? '保留项' : '旧事实', merge ? '' : 'older_card'),
      sideView(view.newer, merge ? '待归档项' : '新事实', merge ? '' : 'newer_card'));
    fill(detail, h('div.memory-review-actions', back), panels);
    back.focus();
    if (merge) {
      if (!view.can_merge) {
        detail.appendChild(h('p.memory-source-note', tr('这组记忆已不符合合并条件，请返回后重新扫描。')));
        return;
      }
      const mergeButton = btn('确认合并并归档重复项', () => request(mergeButton, () => Api.mergeMemoryDuplicate(ctx.user, pair), result => {
        if (!signal.aborted) dialog.close();
        const published = result.archive_export === 'published';
        toast(tr(published ? '已合并，重复项已归档。' : '已合并，快照已保存；Markdown 导出待重试。'),
          { kind: published ? 'success' : 'warning' });
        void ctx.refresh().catch(() => {
          if (ctx.active) toast(tr('合并已完成，记忆列表刷新失败。'), { kind: 'error' });
        });
      }, '正在提交合并…'), 'primary');
      detail.append(h('p.memory-source-note', tr('只移出右侧重复项；保留项的正文、权重和有效期不变，来源会合并。')),
        h('div.memory-review-actions', mergeButton));
      return;
    }
    if (!view.can_confirm) {
      detail.appendChild(h('p.memory-source-note', tr('未满足确认条件，当前对照仅供核查。')));
      return;
    }
    const scope = h('input.input', { maxLength: 120 });
    const oldText = h('textarea.textarea', { rows: 3, maxLength: 300 });
    const newText = h('textarea.textarea', { rows: 3, maxLength: 300 });
    const consent = h('input', { type: 'checkbox' });
    const confirm = btn('确认记录替代', () => {
      const older_card = detail.querySelector('[name=older_card]:checked')?.value;
      const newer_card = detail.querySelector('[name=newer_card]:checked')?.value;
      const older_text = oldText.value.trim();
      const newer_text = newText.value.trim();
      if (!consent.checked || !scope.value.trim() || !older_card || !newer_card || !older_text || !newer_text ||
          older_text === newer_text || !view.older.content.includes(older_text) || !view.newer.content.includes(newer_text)) {
        showError(tr('请分别选择两边原话，填写同一范围和两段不同的记忆原句，并勾选确认。'));
        return;
      }
      void request(confirm, () => Api.confirmMemoryReplacement(ctx.user, {
        ...pair, scope: scope.value.trim(), older_text, newer_text, older_card, newer_card,
      }), () => {
        if (!signal.aborted) dialog.close();
        toast(tr('已记录事实替代，记忆原文未修改。'), { kind: 'success' });
      }, '正在记录替代…');
    }, 'primary');
    detail.append(field('项目 / 属性 / 适用范围', scope),
      h('div.memory-review-grid', field('要标为历史的原句', oldText), field('新事实的原句', newText)),
      h('label.memory-review-consent', consent, tr('我确认两条原话针对同一项目、属性和范围，且新事实明确取代旧事实。')),
      h('div.memory-review-actions', confirm));
  }

  void request(null, () => Api.getMemoryDuplicateReport(ctx.user, signal), drawReport);
}
