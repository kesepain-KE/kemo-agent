import { t as tr } from '../i18n'
import { Api, Overlay, h, icon, mutate, toast, closeOverlays } from './shared.js'

export function openNewMemory(user) {
    let content = '';
    Overlay.modal({
      title: tr('新建长期记忆'),
      sub: '当前界面固定创建到永久层（permanent）',
      body: h('div', { style: { display: 'flex', flexDirection: 'column', gap: 'var(--s-4)' } },
        h('div.banner.banner-info',
          h('span', { html: icon('info') }),
          h('div', '接口在省略 tier 时默认落到 seven_days，界面显式传 permanent，避免意图与结果不一致。'),
        ),
        h('div.field',
          h('label.field-label', tr('记忆内容')),
          h('textarea.textarea.mono', { rows: 8, placeholder: '要长期保留的事实、约定或结论…', oninput: (e) => { content = e.target.value; } }),
          h('div.field-hint', tr('正文不能为空，最多 4000 字。')),
        ),
      ),
      foot: [
        h('button.btn.btn-ghost', { onclick: () => Overlay.stack[Overlay.stack.length - 1].close() }, tr('取消')),
        h('button.btn.btn-primary', {
          onclick: () => {
            if (Array.from(content.replace(/\r\n?/g, '\n').trim()).length > 4000) { toast(tr('记忆内容不能超过 4000 字'), { kind: 'error' }); return; }
            if (!content.trim()) { toast(tr('内容不能为空'), { kind: 'error' }); return; }
            void mutate(() => Api.putMemory(user, `memory_${Date.now()}.md`, content.trim(), 'permanent'), tr('永久记忆已创建'), closeOverlays);
          },
        }, tr('创建')),
      ],
    });
  }
