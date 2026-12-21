import { manualRefresh } from './shared.js'
import { t as tr } from '../i18n'
import { ApiError } from '../api/transport'
import { Api, fill, h, makeCopyButton } from './shared.js'

const levels = {
  initial: '用户初始正文', guidance: '用户引导正文', interim: '助手临时正文', final: '助手最终正文',
};

export function mountMemorySources(host, user, memoryRef, isActive) {
  let abort = new AbortController();
  const status = h('p.memory-source-note', { role: 'status' });
  const archives = h('div.memory-source-archives');
  const refresh = h('button.btn.btn-outline.btn-sm', { type: 'button', onclick: () => manualRefresh(() => loadArchives(0)) }, tr('刷新来源'));
  const more = h('button.btn.btn-ghost.btn-sm', { type: 'button', hidden: true }, tr('更多历史来源'));
  host.append(status, archives, h('div.memory-source-actions', refresh, more));

  async function request(button, notice, query, render) {
    const { signal } = abort;
    button.disabled = true;
    fill(notice, tr('正在读取来源…'));
    try {
      const result = await Api.getMemorySources(user, memoryRef, query, signal);
      if (signal.aborted || !isActive()) return false;
      render(result);
      return true;
    } catch (error) {
      if (!signal.aborted && isActive()) {
        fill(notice, tr(error instanceof ApiError && error.status === 404 ? '记忆不存在或引用已失效' : '来源读取失败，请重试'));
      }
      return false;
    } finally {
      button.disabled = false;
    }
  }

  function renderArchive(archive) {
    const cards = h('ol.memory-source-cards');
    const notice = h('p.memory-source-note', { role: 'status' });
    const next = h('button.btn.btn-ghost.btn-sm', { type: 'button' }, tr('更多来源卡片'));
    function addCards(group) {
      for (const card of group.cards) {
        const location = JSON.stringify({ archive_id: archive.archive_id, anchor_card_id: card.card_id });
        cards.appendChild(h('li', h('span', `#${card.seq} · ${tr(levels[card.raw_level])} · ${card.evidence_date}`),
          makeCopyButton(location, tr('复制卡片坐标'))));
      }
      next.hidden = group.next_card_offset === null;
      next.onclick = () => request(next, notice, { archiveId: archive.archive_id, offset: group.next_card_offset }, result => {
        fill(notice);
        if (result.archives[0]) addCards(result.archives[0]);
        else { fill(cards); next.hidden = true; fill(notice, tr('来源已失效')); }
      });
    }
    addCards(archive);
    return h('section.memory-source-archive',
      h('strong', archive.session_id),
      h('small', `${tr('归档日期')}：${archive.archive_date} · ${archive.source}`),
      archive.card_attribution_unresolved ? h('p.memory-source-note', tr('拆分后只有归档来源，未确认卡片归属')) : null,
      cards, notice, next);
  }

  function loadArchives(offset) {
    if (offset === 0) {
      abort.abort();
      abort = new AbortController();
      fill(archives);
      more.hidden = true;
    }
    return request(offset ? more : refresh, status, { offset }, result => {
      if (result.status === 'no_registration') fill(status, tr('此记忆没有登记过历史来源'));
      else if (result.status === 'sources_unavailable') fill(status, tr('来源已失效或暂不可用，记忆正文仍保留'));
      else fill(status, tr('这些坐标记录记忆的形成与修订，不代表当前正文都由旧卡片证明。'));
      if (!result.has_sources) fill(archives);
      for (const archive of result.archives) archives.appendChild(renderArchive(archive));
      more.hidden = result.next_offset === null;
      more.onclick = () => loadArchives(result.next_offset);
    });
  }
  void loadArchives(0);
  return () => abort.abort();
}
