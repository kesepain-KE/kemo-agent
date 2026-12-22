import { SpringSelect } from '../components/SpringSelect'
import { t as tr } from '../i18n'
import { NumberInput, SettingRow, Toggle, type UserConfigDraft, type GlobalConfigDraft } from './settingsSupport'

export function MemoryInjectionSettings({ userDraft, globalDraft, inheritedProfile, setUserDraft, setGlobalDraft }: {
  userDraft: UserConfigDraft
  globalDraft: GlobalConfigDraft
  inheritedProfile: unknown
  setUserDraft: (value: UserConfigDraft) => void
  setGlobalDraft: (value: GlobalConfigDraft) => void
}) {
  const tiered = globalDraft.memory.prompt_injection && userDraft.memory.tiered_prompt_injection
  return <article className="setting-section">
    <div className="setting-section-head"><strong>{tr('记忆注入')}</strong><span>{tr('按文件数量截断单次 Prompt，不限制磁盘中的记忆库存。')}</span></div>
    <SettingRow title="记忆模式" description="仅影响当前用户；可继承全局默认，或单独选择陪伴模式和工作模式。" source="user" control={<SpringSelect className="config-field settings-choice" aria-label={tr('记忆模式')} value={userDraft.memory.profile || ''} onChange={(event) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, profile: event.target.value || undefined } })}>
      <option value="">{tr('继承全局默认')} · {inheritedProfile === 'work' ? tr('工作模式') : tr('陪伴模式')}</option>
      <option value="companion">{tr('陪伴模式')}</option><option value="work">{tr('工作模式')}</option>
    </SpringSelect>} />
    <div className="memory-injection-card">
      <SettingRow title="自动注入记忆" description="关闭后仍可通过工具检索记忆。" source="global" control={<Toggle checked={globalDraft.memory.prompt_injection} label="自动注入记忆" onChange={(value) => setGlobalDraft({ ...globalDraft, memory: { ...globalDraft.memory, prompt_injection: value } })} />} />
      {!globalDraft.memory.prompt_injection ? <p className="settings-injection-status" role="status">{tr('总开关已关闭，用户选择将在开启后生效。')}</p> : null}
      <div className="memory-injection-options" role="group" aria-label={tr('记忆注入')}>
        <SettingRow title="注入层级记忆" description="周、月、半年及永久记忆。" source="user" control={<Toggle disabled={!globalDraft.memory.prompt_injection} checked={userDraft.memory.tiered_prompt_injection} label="注入层级记忆" onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, tiered_prompt_injection: value } })} />} />
        <SettingRow title="注入临时重要记忆" description="普通变化按段标记失效；遗忘、暂停使用或来源异常时阻止注入。" source="user" control={<Toggle disabled={!globalDraft.memory.prompt_injection} checked={userDraft.memory.important_prompt_injection} label="注入临时重要记忆" onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, important_prompt_injection: value } })} />} />
      </div>
    </div>
    <SettingRow title="热画像取材" description="与分层注入独立。永久层只取稳定的关系偏好，不会注入整层正文。" source="user" control={
      <div role="group" aria-label={tr('热画像取材')} style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
        {Object.entries({ seven_days: '七日', one_month: '一月', half_year: '半年', permanent: '永久偏好' }).map(([tier, label]) => {
          const selected = userDraft.memory.portrait_sources ?? []
          return <label key={tier} style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
            <input type="checkbox" checked={selected.includes(tier)} onChange={event => setUserDraft({ ...userDraft, memory: {
              ...userDraft.memory, portrait_sources: event.target.checked ? [...selected, tier] : selected.filter(t => t !== tier),
            } })} />{tr(label)}
          </label>
        })}
      </div>
    } />
    {!tiered && <p className="settings-injection-status">{tr('先启用上方开关')} · {tr('注入层级记忆')}</p>}
    {([['seven_days', '周记忆上限'], ['one_month', '月记忆上限'], ['half_year', '半年记忆上限']] as const).map(([key, title]) =>
      <SettingRow key={key} title={title} description={key + ' 层单次最多注入的文件数量'} source="user" control={
        <NumberInput disabled={!tiered} label={tr(title)} value={userDraft.memory.temporary_injection_limits[key]}
          onChange={value => setUserDraft({ ...userDraft, memory: { ...userDraft.memory,
            temporary_injection_limits: { ...userDraft.memory.temporary_injection_limits, [key]: value },
          } })} />
      } />)}
  </article>
}
