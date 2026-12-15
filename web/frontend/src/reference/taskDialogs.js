import { t as tr } from '../i18n'
import { h, fill, Current, emptyState, Overlay, mutate, Api, Store, readDetail, renderMarkdownWithWidgets } from './shared.js'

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
