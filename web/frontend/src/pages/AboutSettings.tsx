import kemoMark from '../../../../kemo-agent.ico'
import { t as tr, useLanguage } from '../i18n'
import { InfoPortrait, InfoRow, InfoSection, ProjectLink } from './SettingsInfo'
import { ecosystem, github, projectDocs, projectIssues, repository } from './siteMeta'

export function AboutSettings() {
  useLanguage()
  return <>
    <InfoSection title="关于 Kemo">
      <div className="settings-info-body">
        <InfoPortrait src={kemoMark} alt="kemo-agent" />
        <p>{tr('kemo-agent 是一个面向个人智能基础设施的本地多用户 Agent Runtime。')}</p>
        <p>{tr('它以 Kemo Tidal Engram 潮汐式生命周期记忆系统为核心，统一编排上下文、子智能体、工具、环境感知、外部扩展与跨平台交互，让智能体能够延续上下文、持续演化，并连接真实世界。')}</p>
        <p className="settings-info-secondary">{tr('版本与更新信息请查看「版本查看」，第三方许可请查看「开源许可」。')}</p>
      </div>
    </InfoSection>
    <InfoSection title="项目入口">
      <InfoRow label="项目仓库"><ProjectLink href={repository}>github.com/kesepain-KE/kemo-agent</ProjectLink></InfoRow>
      <InfoRow label="在线文档"><ProjectLink href={projectDocs}>kesepain-ke.github.io</ProjectLink></InfoRow>
      <InfoRow label="问题反馈"><ProjectLink href={projectIssues}>github.com · Issues</ProjectLink></InfoRow>
      <InfoRow label="更新记录"><ProjectLink href={`${repository}/releases`}>github.com · Releases</ProjectLink></InfoRow>
    </InfoSection>
    <InfoSection title="技术栈">
      <InfoRow label="后端">Python · FastAPI · Starlette · Pydantic · SQLite</InfoRow>
      <InfoRow label="前端">React · TypeScript · Vite · TanStack Query</InfoRow>
      <InfoRow label="运行与部署">Windows · Linux · macOS · Docker</InfoRow>
      <InfoRow label="随包原生组件">fd · simple · cppjieba</InfoRow>
      <div className="settings-info-body settings-info-secondary">{tr('完整依赖清单请查看「开源许可」。')}</div>
    </InfoSection>
    <InfoSection title="Kemo 生态">
      {ecosystem.map(([name, description]) => <InfoRow key={name} label={description}>
        <ProjectLink href={`${github}/${name}`}>{name}</ProjectLink>
      </InfoRow>)}
    </InfoSection>
  </>
}
