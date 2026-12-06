import { t as tr, useLanguage } from '../i18n'
import { InfoPortrait, InfoRow, InfoSection, ProjectLink } from './SettingsInfo'
import { contributions, github, maintainer, maintainerAvatar, maintainerEmail, maintainerSite, projectIssues, repository } from './siteMeta'

export function DeveloperSettings() {
  useLanguage()
  return <>
    <InfoSection title="开发者与维护者">
      <div className="settings-info-body">
        <InfoPortrait src={maintainerAvatar} alt={maintainer} avatar />
        <p><strong>{maintainer}</strong></p>
        <p>{tr('开发者，技术极客与理想爱好者。关注个人智能体、嵌入式软硬件与本地优先的基础设施，持续建设 Kemo 生态。')}</p>
      </div>
    </InfoSection>
    <InfoSection title="项目理念">
      <div className="settings-info-body">
        <p>{tr('希望智能体不只是一次回答的窗口，而是能够长期理解上下文、可靠承担任务、并始终由用户掌握方向的个人工作空间。')}</p>
        <p>{tr('做真正减负的工具，保持克制、可预期和透明。')}</p>
      </div>
    </InfoSection>
    <InfoSection title="公开链接">
      <InfoRow label="GitHub"><ProjectLink href={github}>github.com/kesepain-KE</ProjectLink></InfoRow>
      <InfoRow label="个人网站"><ProjectLink href={maintainerSite}>kesepain.com</ProjectLink></InfoRow>
      <InfoRow label="联系邮箱"><a className="settings-info-link" href={`mailto:${maintainerEmail}`}>{maintainerEmail}</a></InfoRow>
    </InfoSection>
    <InfoSection title="参与贡献">
      <div className="settings-info-body">
        <p>{tr('欢迎提交问题、体验建议、文档改进与功能贡献。提交 Pull Request 前，请说明改变什么、为什么改变，以及如何验证。')}</p>
        <div className="settings-info-actions">
          <ProjectLink href={contributions}>{tr('贡献指南')}</ProjectLink>
          <ProjectLink href={`${projectIssues}/new/choose`}>{tr('提交问题')}</ProjectLink>
          <ProjectLink href={repository}>{tr('查看源码')}</ProjectLink>
        </div>
      </div>
    </InfoSection>
    <InfoSection title="致谢">
      <div className="settings-info-body">
        <p>{tr('感谢所有通过问题、建议、测试与代码参与本项目的开发者，以及让本地优先软件成为可能的开源社区。')}</p>
      </div>
    </InfoSection>
  </>
}
