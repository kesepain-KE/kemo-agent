import { t as tr } from '../i18n'
import { Api, Current, Overlay, h, mutate, renderMarkdownWithWidgets } from './shared.js'
import { useKnowledgeClipboard } from '../store/knowledgeClipboard'

export const SCOPE_LABEL = {
  get user() { return tr('用户'); },
  get shared() { return tr('共享'); },
  get global() { return tr('全局'); },
};
export const parentPath = (path) => path.split('/').slice(0, -1).join('/');
export const joinPath = (parent, name) => [parent, name].filter(Boolean).join('/');

export function pathDialog(entry, mode, canLeave, updated) {
    const ctx = Current;
    const title = mode === 'file' ? '新建文件' : '重命名';
    const creating = mode === 'file';
    const renaming = mode === 'rename';
    const parent = entry.kind === 'directory' ? entry.relative_path : parentPath(entry.relative_path);
    const initial = creating ? joinPath(parent, 'untitled.md') : entry.relative_path;
    const input = h('input.input', { value: initial, 'aria-label': tr(renaming ? '名称' : '相对路径'), required: true });
    if (renaming) input.value = entry.name;
    const form = h('form.knowledge-path-form', { onsubmit: async event => {
      event.preventDefault();
      const value = input.value.trim();
      if (!value || !await canLeave() || !ctx.active) return;
      if (renaming && /[/\\]/.test(value)) { input.setCustomValidity(tr('名称不能包含路径分隔符')); input.reportValidity(); return; }
      const targetScope = entry.scope;
      const targetPath = renaming ? joinPath(parentPath(entry.relative_path), value) : value;
      submit.disabled = true;
      const success = await mutate(() => creating
        ? Api.createKnowledgeEntry(ctx.user, entry.scope, targetPath, mode)
        : Api.transferKnowledgeEntry(ctx.user, entry.scope, entry.relative_path, 'move', targetScope, targetPath),
      tr('知识目录已更新'), () => {
        if (renaming) useKnowledgeClipboard.getState().discard(entry.scope, entry.relative_path);
        updated(targetPath);
        dialog.close();
      });
      if (!success && ctx.active) submit.disabled = false;
    } });
    input.addEventListener('input', () => input.setCustomValidity(''));
    form.append(h('label', tr(renaming ? '名称' : '相对路径'), input), h('small.knowledge-path-hint', tr('路径相对于所选知识库根目录；同名目标不会被覆盖。')));
    const submit = h('button.btn.btn-primary', { type: 'submit' }, tr('确认'));
    form.appendChild(h('div.knowledge-dialog-actions', h('button.btn.btn-ghost', { type: 'button', onclick: () => dialog.close() }, tr('取消')), submit));
    const dialog = Overlay.modal({ title: tr(title), sub: `${SCOPE_LABEL[entry.scope]} / ${entry.relative_path}`, body: form, size: 'sm' });
  }

export function openKnowledgeZoom(doc, content, links) {
  const body = renderMarkdownWithWidgets(content, { links: { ...links, onOpen(file) {
    dialog.close();
    return links?.onOpen?.(file) ?? false;
  } } });
  const dialog = Overlay.modal({ title: doc.name || doc.title, sub: doc.relative_path, size: 'knowledge', body,
    foot: [h('button.btn.btn-ghost', { onclick: () => dialog.close() }, tr('关闭'))] });
}
