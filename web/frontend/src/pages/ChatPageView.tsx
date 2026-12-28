import { WelcomeTasks, WelcomeMetrics } from '../components/WelcomeCards'
import { t as tr, useLanguage } from '../i18n'
import { RenderBoundary } from '../components/RenderBoundary'
import { Suspense, lazy, memo, useCallback, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ChevronUp, ListChecks, X } from 'lucide-react'
import { KemoIcon, ReferenceIcon } from '../components/KemoIcon'
import { AgentComposer } from '../components/AgentComposer'
import { CopyLabel } from '../components/CopyLabel'
import { ComposerContextUsage } from '../components/ComposerContextUsage'
import { KemoLogo } from '../components/KemoLogo'
import { ComposerReasoningSelect } from '../components/ComposerReasoningSelect'
import { ComposerModelSelect } from '../components/ComposerModelSelect'
import taskPlanStyles from '../components/TaskPlanBubble.module.css'
import { PlainTextMessage } from '../components/Chat/PlainTextMessage'
import { copyableAssistantText, type InlineWidgetAction } from '../components/Chat/inlineWidgetProtocol'
import { CapabilityReferenceDrawer, type CapabilityReferenceItem } from '../components/CapabilityReferenceDrawer'
import { ComposerMessagePanel } from '../components/ComposerMessagePanel'
import { KnowledgeReferenceDrawer } from '../components/KnowledgeReferenceDrawer'
import { SubagentToolCard } from '../components/SubagentProgressBubble'
import { statusLabel } from '../components/ModuleUi'
import type { ScheduledTaskItem } from '../components/RecentActivityCard'
import { GuidanceHandoffNotice, ReasoningTrace, ToolCallCard, UsageCard } from '../components/RunEventCards'
import { TaskPlanBubble, taskPlanFromSummary } from '../components/TaskPlanBubble'
import { HistoricalRunTodo, RunTodoCard } from '../components/RunTodoCard'
import { UserDecisionCards, useUserDecisions } from '../components/UserDecisionCards'
import { UserMessageNavigator, type UserMessageMarker } from '../components/UserMessageNavigator'
import type { ChatItem, PlanSummary, RuntimeStatusResponse } from '../types/api'
import type { TodoBoard } from '../api/todo'
import type { PendingUploadedFile } from '../store/chatDrafts'
import {
  partitionAssistantTurnItems,
  terminalPlanStatuses,
  type ConversationBlock,
} from './chatState'
import {
  greetingLabel,
  GuidanceMessage,
  guidanceDetailLabel,
  guidanceTitleLabel,
  MediaArtifactCard,
  PendingAttachmentTray,
  TaskPlanRecord,
  UserAttachmentCard,
  UserMessageAvatar,
} from './chatPresentation'
import { HISTORY_PAGE_SIZE } from './chatRunSupport'
import { HistoryProcess } from './HistoryProcess'
import { FollowUpQueue } from './FollowUpQueue'
import { groupAssistantOutput, type OutputItem } from './assistantOutput'
import { CONVERSATION_COMMAND_EVENT, type ConversationCommandAction } from '../components/appShellConfig'

const MarkdownMessage = lazy(async () => ({
  default: (await import('../components/Chat/MarkdownMessage')).MarkdownMessage,
}))

type AssistantTurnBlock = Extract<ConversationBlock, { kind: 'assistant' }>
type AssistantMessageItem = Extract<ChatItem, { kind: 'message' }>
type HandoffItem = Extract<ChatItem, { kind: 'guidance_handoff' }>

function sameItemSequence(left?: readonly ChatItem[], right?: readonly ChatItem[]) {
  if (left === right) return true
  if (!left || !right || left.length !== right.length) return false
  return left.every((item, index) => item === right[index])
}

function turnRevealItems(items: ChatItem[], candidates?: ReadonlySet<ChatItem>) {
  if (!candidates?.size) return
  let matches: ChatItem[] | undefined
  for (const item of items) {
    if (candidates.has(item)) (matches ??= []).push(item)
  }
  return matches
}

interface AssistantTurnProps {
  block: AssistantTurnBlock
  user: string
  sessionId: string
  finishedTodoId?: string
  dockedPlanId?: string
  running: boolean
  revealItems?: readonly ChatItem[]
  followReveal?: () => void
  handoffRunId?: string
  conversationBusy: string
  lastUserMessage: ChatItem | undefined
  copiedItem: string
  resolvePlan: (plan: PlanSummary) => PlanSummary
  revealPlan: (plan: PlanSummary) => void
  regenerateLastResponse: () => void | Promise<void>
  copyMessage: (id: string, content: string) => void | Promise<void>
  handleWidgetAction: (action: InlineWidgetAction) => void
}

export function assistantTurnPropsEqual(
  previous: Readonly<AssistantTurnProps>,
  next: Readonly<AssistantTurnProps>,
) {
  if (
    previous.user !== next.user
    || previous.block.id !== next.block.id
    || previous.block.planId !== next.block.planId
    || previous.block.planTail !== next.block.planTail
    || previous.sessionId !== next.sessionId
    || previous.finishedTodoId !== next.finishedTodoId
    || previous.dockedPlanId !== next.dockedPlanId
    || previous.running !== next.running
    || !sameItemSequence(previous.revealItems, next.revealItems)
    || previous.followReveal !== next.followReveal
    || previous.handoffRunId !== next.handoffRunId
    || previous.conversationBusy !== next.conversationBusy
    || previous.lastUserMessage !== next.lastUserMessage
    || previous.copiedItem !== next.copiedItem
    || previous.resolvePlan !== next.resolvePlan
    || previous.revealPlan !== next.revealPlan
    || previous.regenerateLastResponse !== next.regenerateLastResponse
    || previous.copyMessage !== next.copyMessage
    || previous.handleWidgetAction !== next.handleWidgetAction
  ) return false
  return sameItemSequence(previous.block.items, next.block.items)
}

const AssistantTurnItem = memo(function AssistantTurnItem({
  item,
  user,
  sessionId,
  handoffs,
  handoffRunId,
  reveal,
  toolBoundary,
  followReveal,
  handleWidgetAction,
}: {
  item: ChatItem
  user: string
  sessionId: string
  handoffs?: HandoffItem[]
  handoffRunId?: string
  reveal: boolean
  toolBoundary?: string
  followReveal?: () => void
  handleWidgetAction: (action: InlineWidgetAction) => void
}) {
  if (item.kind === 'context_compression' || item.kind === 'subagent_progress') return null
  if (item.kind === 'retry_boundary') {
    return <div className={`retry-boundary ${item.phase}`}>
      {item.phase === 'snapshot'
        ? `第 ${item.attempt} 次尝试未完成 · 已保留快照`
        : `第 ${item.attempt} 次尝试继续执行`}
    </div>
  }
  if (item.kind === 'reasoning') return <ReasoningTrace item={item} reveal={reveal} toolBoundary={toolBoundary} onRevealLayout={followReveal} />
  if (item.kind === 'execution_marker') return null
  if (item.kind === 'tool') {
    return <>
      {item.name === 'subagent_dispatch' || item.name === 'agent_spawn'
        ? <SubagentToolCard item={item} user={user} sessionId={sessionId} />
        : <ToolCallCard item={item} user={user} sessionId={sessionId} />}
      {handoffs?.map((handoff) => <GuidanceHandoffNotice key={handoff.id} item={handoff} user={user} sessionId={sessionId}
        actionable={item.status === 'running' && Boolean(handoffRunId && handoffRunId === handoff.runId)} />)}
    </>
  }
  if (item.kind === 'media') return <MediaArtifactCard user={user} artifact={item.artifact} />
  if (item.kind === 'usage' || item.kind === 'task_plan' || item.kind === 'guidance' || item.kind === 'guidance_handoff') return null
  if (item.kind === 'error') return <div className="chat-error">{item.content}</div>
  if (item.kind !== 'message' || item.role !== 'assistant') return null
  return (
    <AssistantResponse
      item={item}
      reveal={reveal}
      followReveal={followReveal}
      handleWidgetAction={handleWidgetAction}
    />
  )
})

const AssistantResponse = memo(function AssistantResponse({
  item,
  reveal,
  followReveal,
  handleWidgetAction,
}: {
  item: AssistantMessageItem
  reveal: boolean
  followReveal?: () => void
  handleWidgetAction: (action: InlineWidgetAction) => void
}) {
  const content = item.content || (item.streaming ? '…' : '')
  return (
    <div className="assistant-response" data-output-id={item.id}>
      <div className="bubble">
        <RenderBoundary fallback={<PlainTextMessage content={content} />}>
          <Suspense fallback={<PlainTextMessage content={content} />}>
            <MarkdownMessage
              content={content}
              streaming={Boolean(item.streaming)}
              reveal={reveal && Boolean(item.streaming)}
              onRevealLayout={followReveal}
              onWidgetAction={handleWidgetAction}
            />
          </Suspense>
        </RenderBoundary>
      </div>
    </div>
  )
})

export const AssistantTurn = memo(function AssistantTurn({
  block,
  user,
  sessionId,
  finishedTodoId,
  dockedPlanId,
  running,
  revealItems,
  followReveal,
  handoffRunId,
  conversationBusy,
  lastUserMessage,
  copiedItem,
  resolvePlan,
  revealPlan,
  regenerateLastResponse,
  copyMessage,
  handleWidgetAction,
}: AssistantTurnProps) {
  useLanguage()
  const { assistantMessages, finalAssistantMessage: lastFinal, usageItems } = useMemo(
    () => partitionAssistantTurnItems(block.items),
    [block.items],
  )
  const plan = block.planTail ? block.items.find(item => item.kind === 'task_plan' && item.plan.plan_id === block.planId) : undefined
  const planStatus = plan?.kind === 'task_plan' ? resolvePlan(plan.plan).status : ''
  const lastUsage = usageItems.at(-1)
  const planUsage = lastUsage?.planTotal && !block.items.slice(block.items.lastIndexOf(lastUsage) + 1)
    .some(item => item.kind === 'execution_marker') ? lastUsage : undefined
  const footerUsage = block.planId
    ? planUsage && terminalPlanStatuses.has(planStatus) ? [planUsage] : []
    : usageItems
  const finalAssistantMessage = block.planId
    ? planStatus === 'completed' && planUsage && lastFinal && !block.items.slice(block.items.lastIndexOf(lastFinal) + 1)
        .some(item => item.kind === 'execution_marker')
      ? lastFinal : undefined
    : lastFinal
  const todoIds = useMemo(() => new Set(block.items.flatMap(item =>
    item.kind === 'usage' && item.integrationId && (item.hasTodo || item.integrationId === finishedTodoId)
      ? [item.integrationId] : [],
  )), [block.items, finishedTodoId])
  const stoppedTodo = !block.planId && lastUsage?.integrationId && todoIds.has(lastUsage.integrationId)
    && (lastUsage.runStatus === 'limited' || lastUsage.runStatus === 'partial') ? lastUsage : undefined
  const foldProcess = Boolean(finalAssistantMessage || stoppedTodo)
  const showRetry = block.planId ? Boolean(finalAssistantMessage) : assistantMessages.length > 0
  const interimReply = !finalAssistantMessage && stoppedTodo
    ? [...assistantMessages].reverse().find(item => item.level !== 'final' && item.content.trim())
    : undefined
  const visibleReply = finalAssistantMessage ?? interimReply
  const { sections, media } = useMemo(() => {
    const media: Extract<ChatItem, { kind: 'media' }>[] = []
    const items = foldProcess ? block.items.filter(item => {
      if (item.kind !== 'media') return true
      media.push(item)
      return false
    }) : block.items
    return { sections: groupAssistantOutput(items, visibleReply, revealItems), media }
  }, [block.items, visibleReply, foldProcess, revealItems])
  const handoffs = useMemo(() => {
    const byExecution = new Map<string, HandoffItem[]>()
    for (const item of block.items) {
      if (item.kind !== 'guidance_handoff') continue
      const matches = byExecution.get(item.executionId)
      if (matches) matches.push(item)
      else byExecution.set(item.executionId, [item])
    }
    return byExecution
  }, [block.items])
  const processId = useId()
  const extrasId = `${processId}-extras`
  const hasExtras = todoIds.size > 0 || media.length > 0
  const [openDetails, setOpenDetails] = useState<string>()
  const detailId = finalAssistantMessage?.id ?? stoppedTodo?.integrationId ?? todoIds.values().next().value
  const detailKey = detailId && JSON.stringify([user, sessionId, detailId])
  const processOpen = detailKey !== undefined && openDetails === detailKey
  const processSections = !foldProcess ? [] : sections.flatMap((section, index) =>
    section.kind === 'process' || section.entry.item.kind === 'history_process' ? [`${processId}-${index}`] : [],
  )
  if (hasExtras) processSections.push(extrasId)
  const processLabel = processOpen ? tr('折叠处理过程') : tr('展开处理过程')
  const replyCopied = finalAssistantMessage?.id === copiedItem
  const footer = (footerUsage.length > 0 || showRetry) && (
    <div className="assistant-turn-footer">
      {footerUsage.length > 0 && <div className="assistant-turn-usage">{footerUsage.map((item) => <UsageCard key={item.id} item={item} />)}</div>}
      {showRetry && (
        <div className="assistant-turn-actions">
          <button
            type="button"
            className="assistant-turn-retry"
            onClick={() => void regenerateLastResponse()}
            disabled={running || Boolean(conversationBusy) || lastUserMessage?.kind !== 'message' || !lastUserMessage.integrationId}
            aria-label="重试智能体回复"
            title="重试智能体回复"
          >
            <KemoIcon name="refresh" size={14} />
          </button>
          {finalAssistantMessage && (
            <button type="button" className={`assistant-turn-copy ${replyCopied ? 'copy-feedback' : ''}`}
              aria-label="复制智能体回复" onClick={() => {
                const text = copyableAssistantText(finalAssistantMessage.content)
                if (text) void copyMessage(finalAssistantMessage.id, text)
              }}>
              <CopyLabel copied={replyCopied} />
            </button>
          )}
        </div>
      )}
    </div>
  )
  const renderItem = ({ item, reveal, toolBoundary }: OutputItem) => {
    if (item.kind === 'task_plan' && item.presentation !== 'reference') {
      const plan = resolvePlan(item.plan)
      return <TaskPlanRecord key={item.id} plan={plan} docked={plan.plan_id === dockedPlanId} onOpen={revealPlan} />
    }
    if (item.kind === 'guidance' && item.finalized) {
      return <GuidanceMessage key={item.id} user={user} item={item} placement="completed" />
    }
    return (
      <AssistantTurnItem
        key={item.id}
        item={item}
        user={user}
        sessionId={sessionId}
        handoffs={item.kind === 'tool' && item.executionId ? handoffs.get(item.executionId) : undefined}
        handoffRunId={handoffRunId}
        reveal={reveal}
        toolBoundary={toolBoundary}
        followReveal={reveal ? followReveal : undefined}
        handleWidgetAction={handleWidgetAction}
      />
    )
  }
  return (
    <article className="msg is-assistant">
      {processSections.length ? (
        <button
          type="button"
          className="msg-avatar is-assistant assistant-process-toggle"
          aria-label={processLabel}
          title={processLabel}
          aria-expanded={processOpen}
          aria-controls={processSections.join(' ')}
          onClick={() => setOpenDetails(processOpen ? undefined : detailKey)}
        >
          {processOpen ? <ChevronUp size={19} aria-hidden="true" /> : <KemoLogo />}
        </button>
      ) : <span className="msg-avatar is-assistant" title="kemo-agent"><KemoLogo /></span>}
      <div className="msg-body">
        {stoppedTodo && <p className="assistant-turn-status" role="status">
          {tr(stoppedTodo.runStatus === 'limited' ? '受限结束' : '部分完成')}
          {interimReply && <> · {tr('助手临时正文')}</>}
        </p>}
        {sections.map((section, index) => {
          const id = `${processId}-${index}`
          if (section.kind === 'standalone') {
            const { item } = section.entry
            return item.kind === 'history_process'
              ? <HistoryProcess key={item.id} id={id} user={user} sessionId={sessionId}
                  integrationId={item.integrationId} lastSeq={item.lastSeq} renderItem={renderItem}
                  open={foldProcess ? processOpen : undefined} />
              : renderItem(section.entry)
          }
          return <div key={section.items[0].item.id} id={id} className="assistant-processing"
              data-foldable={foldProcess || undefined} inert={foldProcess && !processOpen} hidden={foldProcess && !processOpen}>
              {section.items.map(renderItem)}
            </div>
        })}
        {footer}
        {hasExtras && <div id={extrasId} className="assistant-turn-extras" hidden={!processOpen}>
          {processOpen && <>
            {media.map(item => <MediaArtifactCard key={item.id} user={user} artifact={item.artifact} />)}
            {Array.from(todoIds, id => <HistoricalRunTodo key={id}
              user={user} sessionId={sessionId} integrationId={id} />)}
          </>}
        </div>}
      </div>
    </article>
  )
}, assistantTurnPropsEqual)

interface ChatPageViewProps {
  [key: string]: any
  items: ChatItem[]
  liveItems: ChatItem[]
  conversationBlocks: ConversationBlock[]
  recentTasks: ScheduledTaskItem[]
  todoBoard?: TodoBoard | null
  todoError?: boolean
  welcomeTokens?: RuntimeStatusResponse['tokens']
  userMessageMarkers: UserMessageMarker[]
  jumpToUserMessage: (marker: UserMessageMarker) => void
  pendingUploads: PendingUploadedFile[]
  capabilityItems: CapabilityReferenceItem[]
  revealItems?: ReadonlySet<ChatItem>
  followReveal?: () => void
}

const UserTurn = memo(function UserTurn({
  item, user, userAvatarUrl, copied, edited, copyMessage, editAndResend, undoing, busy,
}: {
  item: Extract<ChatItem, { kind: 'message' }>
  user: string
  userAvatarUrl?: string
  copied: boolean
  edited: boolean
  copyMessage: (id: string, content: string) => void
  editAndResend?: () => void
  undoing: boolean
  busy: boolean
}) {
  useLanguage()
  return (
    <article className="msg is-user" data-user-message-id={item.id}
      data-integration-number={item.integrationNumber}>
      <UserMessageAvatar avatarUrl={userAvatarUrl} user={user} />
      <div className="msg-body">
        {item.content ? <div className="bubble"><PlainTextMessage content={item.content} /></div> : null}
        {item.attachments?.length ? (
          <div className="user-attachment-list">
            {item.attachments.map((attachment, index) => (
              <UserAttachmentCard key={attachment.asset_id || `${attachment.name}_${index}`} user={user} attachment={attachment} />
            ))}
          </div>
        ) : null}
      </div>
      <div className="user-message-actions">
        {item.edited ? <span className="edited-label">{tr("编辑后重发")}</span> : null}
        {edited ? <span className="edited-label">{tr("已用于重发")}</span> : null}
        {editAndResend ? <button type="button" onClick={editAndResend} disabled={!item.integrationId || busy} aria-label={tr("编辑后重发")}><KemoIcon name="edit" size={12} />{undoing ? tr('正在撤销…') : tr('编辑重发')}</button> : null}
        <button type="button" className={copied ? 'copy-feedback' : undefined} onClick={() => void copyMessage(item.id, item.content)} disabled={!item.content} aria-label={tr("复制消息")}><CopyLabel copied={copied} size={12} /></button>
      </div>
    </article>
  )
})

export function ChatPageView(props: ChatPageViewProps) {
  useLanguage()
  const {
    firstVisit, isMember, showWelcome, scrollRef, handleChatScroll, handleHistoryWheel, handleChatContentClick, sessionId, historyQuery,
    sessionWritable = true, persistedRunStatus, effectiveRunId, stopNotice,
    durableShellReason, forceStopNotice, forceStopRequesting, canForceStop, stopPersistedExecution,
    user, overview, reasoningControl, activePlan, dockedPlan, activeTaskOpen, setActiveTaskOpen, navigate, setDraft,
    recentTasks, welcomeTokens, liveItems, items, historyData, conversationBlocks, userAvatarUrl, revealItems, followReveal,
    editedSources, running, lastUserMessage, editAndResend, conversationBusy, conversationFeedback, setConversationFeedback, copyMessage, copiedItem,
    resolvePlan, revealPlan, showFollowOutput, handleScrollIntent, resumeFollowingOutput, userMessageMarkers, totalRounds,
    navigatingMessage, jumpToUserMessage, runRetryNotice, setRunErrorNotice, runErrorNotice, connectionNotice,
    taskPlanDockRef, collapsedPlans, todoBoard = null, todoError = false,
    planActions, guidancePreviewItem, followUpQueue, queueFollowUp, guideDraft, reorderNextTurnMessages, liveSessionId, removeNextTurnMessage,
    setNextTurnMessageStatus, draft, stopping, pendingUploads, uploading,
    uploadFeedback, setUploadFeedback, setPendingUploads, editingSource, cancelEditAndResend,
    regenerateLastResponse, uploadFiles, setCapabilityDrawerOpen,
    setKnowledgeDrawerOpen, sendGuidance, send, stopCurrentRun, knowledgeDrawerOpen,
    knowledgeQuery, referenceKnowledge, referenceKnowledgeDirectory, capabilityDrawerOpen, capabilityItems, expandsQuery, skillsQuery,
    packagesQuery, referencePackage, initializePackage, restoreFollowUp, referenceCapability,
  } = props
  const taskSessionId = sessionId || (running ? liveSessionId : '') || ''
  const dockScope = JSON.stringify([user, taskSessionId])
  const decisionProps = useUserDecisions(user, sessionWritable ? taskSessionId : '', running)
  const activeTodo = todoBoard?.finished ? null : todoBoard
  const showTodo = Boolean(activeTodo || !todoBoard?.finished && todoError && (
    running || persistedRunStatus === 'active' || persistedRunStatus === 'result_pending'
  ))
  const hasDockCards = showTodo || Boolean(dockedPlan) || decisionProps.decisions.length > 0
  const [openDockScope, setOpenDockScope] = useState<string>()
  const dockOpen = hasDockCards && openDockScope === dockScope
  const dockToggle = useRef<HTMLButtonElement>(null)
  const dockId = useId()
  useLayoutEffect(() => { setOpenDockScope(undefined) }, [dockScope, hasDockCards])
  const visibleFollowUpCount = followUpQueue.filter((message: { status: string }) => message.status !== 'guiding').length
  const overviewMatches = overview?.session_id === (sessionId || '')
  const copyMessageRef = useRef<(id: string, content: string) => void | Promise<void>>(copyMessage)
  const revealPlanRef = useRef<(plan: PlanSummary) => void>(revealPlan)
  const regenerateLastResponseRef = useRef<() => void | Promise<void>>(regenerateLastResponse)
  useLayoutEffect(() => {
    copyMessageRef.current = copyMessage
    revealPlanRef.current = plan => {
      if (plan.plan_id === dockedPlan?.plan_id) setOpenDockScope(dockScope)
      revealPlan(plan)
    }
    regenerateLastResponseRef.current = regenerateLastResponse
  }, [copyMessage, regenerateLastResponse, revealPlan, dockScope, dockedPlan?.plan_id])
  const stableCopyMessage = useCallback((id: string, content: string) => copyMessageRef.current(id, content), [])
  const stableRevealPlan = useCallback((plan: PlanSummary) => revealPlanRef.current(plan), [])
  const stableRegenerateLastResponse = useCallback(() => regenerateLastResponseRef.current(), [])
  const widgetActionRef = useRef<(action: InlineWidgetAction) => void>(() => {})
  useLayoutEffect(() => {
    widgetActionRef.current = (action: InlineWidgetAction) => {
      if (action.type === 'copy') {
        void copyMessage('widget-action', action.text)
        return
      }
      if (!sessionWritable) return
      if (editingSource) {
        setConversationFeedback({ tone: 'error', text: tr('请先发送或取消当前编辑，再使用此操作。') })
        return
      }
      if (action.type === 'fill-input' || running || stopping) {
        setDraft(action.text)
        window.requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus())
        return
      }
      void send(action.text)
    }
  })
  const handleWidgetAction = useCallback((action: InlineWidgetAction) => widgetActionRef.current(action), [])

return (
  <div className={`chat-layout${showWelcome ? ' welcome-mode' : ''}`}>
    <div className="chat-scroll-stage">
      {hasDockCards && <div className={taskPlanStyles.sideRail} data-open={dockOpen} onKeyDown={event => {
        if (event.key === 'Escape' && dockOpen && dockToggle.current?.getClientRects().length) {
          event.stopPropagation()
          setOpenDockScope(undefined)
          dockToggle.current.focus({ preventScroll: true })
        }
      }}>
        <button ref={dockToggle} type="button" className={`icon-btn ${taskPlanStyles.dockToggle}`}
          aria-label={tr('对话任务侧栏')} title={tr('对话任务侧栏')} aria-expanded={dockOpen} aria-controls={dockId}
          onClick={() => setOpenDockScope(dockOpen ? undefined : dockScope)}>
          {dockOpen ? <X size={17} aria-hidden="true" /> : <ListChecks size={17} aria-hidden="true" />}
        </button>
        <div className={taskPlanStyles.sideDock} ref={taskPlanDockRef} id={dockId}
          tabIndex={0} role="region" aria-label={tr('对话任务侧栏')}>
          {showTodo && <RunTodoCard key={activeTodo?.integration_id ?? dockScope} board={activeTodo} error={todoError} />}
          {dockedPlan && <TaskPlanBubble
            className={taskPlanStyles.sideCard}
            {...taskPlanFromSummary(dockedPlan)}
            collapsed={collapsedPlans.has(dockedPlan.plan_id)}
            {...planActions(dockedPlan)}
          />}
          <UserDecisionCards key={dockScope} {...decisionProps} />
        </div>
      </div>}
      <div className="chat-scroll" data-reading-scope={dockScope} ref={scrollRef} onScroll={handleChatScroll}
        onPointerDown={event => {
          const el = event.currentTarget
          if (event.target === el && event.nativeEvent.offsetX >= el.clientWidth) handleScrollIntent()
        }}
        onWheelCapture={event => {
          if (event.deltaY && !event.ctrlKey && event.currentTarget.contains(event.target as Node)) handleScrollIntent(event.deltaY)
        }}
        onTouchMove={event => {
          if (event.currentTarget.contains(event.target as Node)) handleScrollIntent()
        }} onWheel={handleHistoryWheel} onClickCapture={handleChatContentClick}>
      {showWelcome && (!sessionId || !historyQuery.isLoading) && (
        <section key={sessionId} className="welcome"><div className="welcome-inner">
          <div className="welcome-hero">
            <div className="welcome-mark"><KemoLogo /></div>
            <h1 className="welcome-hi">{greetingLabel()}，<span className="welcome-user">{user || tr('用户')}</span></h1>
            <p className="welcome-sub">{tr("kemo-agent 已就绪。描述目标即可开始，需要计划的任务会先生成草案再等确认。")}</p>
            {firstVisit && sessionWritable && <div className="welcome-start">
              {!isMember && !overview?.provider?.configured && <button className="btn btn-primary"
                onClick={() => navigate('/settings?' + new URLSearchParams({ user, tab: 'provider' }))}>{tr('编辑 Provider 配置')}</button>}
              <button className="btn btn-outline" onClick={() => setKnowledgeDrawerOpen(true)}><ReferenceIcon name="knowledge" small />{tr('知识库')}</button>
              <button className="btn btn-outline" onClick={() => setCapabilityDrawerOpen(true)}><ReferenceIcon name="blocks" small />{tr('能力引用')}</button>
            </div>}
          </div>
          {activePlan && !dockedPlan && <div className="card card-pad">
            <div className="section-title"><ReferenceIcon name="tasks" small />{activePlan.title}<span className="badge">{statusLabel(activePlan.status)}</span></div>
            <p className="page-desc">{activePlan.description}</p>
            <div className="progress-track"><div className="progress-fill" style={{ width: `${activePlan.progress.percent}%` }} /></div>
            <div className="toolbar"><button className="btn btn-ghost btn-sm" onClick={() => setActiveTaskOpen((value: boolean) => !value)}>{activeTaskOpen ? tr('收起步骤') : tr('展开步骤')}</button>
              <button className="btn btn-outline btn-sm" onClick={() => navigate(`/tasks?user=${encodeURIComponent(user)}&session=${encodeURIComponent(sessionId)}`)}>{tr("任务中枢")}</button></div>
            {activeTaskOpen && activePlan.steps.slice(0, 6).map((step: PlanSummary['steps'][number]) => <div className="list-row" key={step.step_id}>{step.title}<span className="badge">{statusLabel(step.status)}</span></div>)}
          </div>}
          <div className="welcome-cols">
            <WelcomeTasks tasks={recentTasks}
              onHub={() => navigate(`/tasks?user=${encodeURIComponent(user)}&session=${encodeURIComponent(sessionId)}`)}
              onSchedule={() => navigate(`/tasks?user=${encodeURIComponent(user)}&tab=cron`)} />
            <div className="welcome-section">
              <div className="welcome-section-head"><div className="welcome-section-title"><ReferenceIcon name="activity" small />{tr("系统状态")}</div></div>
              <WelcomeMetrics tokens={welcomeTokens} user={user} />
            </div>
          </div>
        </div></section>
      )}
      {historyQuery.isLoading && <div className="center-state">{tr("正在加载历史…")}</div>}
      {historyQuery.isError && sessionId && liveItems.length === 0 && <div className="center-state error">{tr("历史读取失败，请刷新后重试；不会把读取错误当作空会话。")}</div>}
      <div className={`chat-stream ${items.length ? 'show' : ''}`}>
        {historyQuery.isFetchingNextPage ? <div className="history-page-status">{tr("正在加载更早对话…")}</div> : null}
        {!historyQuery.hasNextPage
          && ((historyData?.pagination?.cursor_unit === 'integration'
            ? historyData.pagination.integration_count : historyData?.pagination?.total_cards) ?? 0) > HISTORY_PAGE_SIZE
          ? <div className="history-page-status complete">{tr("已到达对话开头")}</div>
          : null}
        {items.length ? <div className="conversation-divider"><span>{tr("当前对话")}</span></div> : null}
        {conversationBlocks.map((block) => {
          if (block.kind === 'user') {
            const item = block.item
            const editable = sessionWritable && !running && lastUserMessage?.id === item.id
              && Boolean(item.content || item.attachments?.length)
            return <UserTurn key={block.id} item={item} user={user} userAvatarUrl={userAvatarUrl}
              copied={copiedItem === item.id} edited={editedSources.has(item.id)} copyMessage={stableCopyMessage}
              editAndResend={editable ? editAndResend : undefined} undoing={editable && conversationBusy === 'edit'}
              busy={editable && Boolean(conversationBusy || uploading || editingSource)} />
          }

          return (
            <RenderBoundary key={JSON.stringify([user, sessionId || liveSessionId, block.id])}>
              <AssistantTurn
                block={block}
                user={user}
                sessionId={sessionId || liveSessionId || ''}
                finishedTodoId={todoBoard?.finished ? todoBoard.integration_id : undefined}
                dockedPlanId={dockedPlan?.plan_id}
                running={running}
                revealItems={turnRevealItems(block.items, revealItems)}
                followReveal={followReveal}
                handoffRunId={running && !stopping ? effectiveRunId : undefined}
                conversationBusy={conversationBusy || (editingSource ? 'edit' : '')}
                lastUserMessage={sessionWritable ? lastUserMessage : undefined}
                copiedItem={copiedItem}
                resolvePlan={resolvePlan}
                revealPlan={stableRevealPlan}
                regenerateLastResponse={stableRegenerateLastResponse}
                copyMessage={stableCopyMessage}
                handleWidgetAction={handleWidgetAction}
              />
            </RenderBoundary>
          )
        })}
        {liveItems.map((item) => item.kind === 'subagent_progress' && item.heartbeatSeconds !== undefined
          ? <div key={item.id} className="history-page-status" role="status">
              {tr('子代理已运行 {minutes} 分钟，仍在执行', { minutes: Math.floor(item.heartbeatSeconds / 60) })}
            </div>
          : null)}
      </div>
      </div>
      <UserMessageNavigator
        markers={userMessageMarkers}
        scrollContainerRef={scrollRef}
        integrationCount={Math.max(totalRounds, historyData?.pagination?.integration_count ?? 0)}
        navigating={navigatingMessage}
        onNavigate={jumpToUserMessage}
      />
    </div>
    <div className="composer-dock composer-zone">
      <div className="composer-auxiliary">
      {persistedRunStatus && <div className="run-retry-bubble" role="status"><span>{
        persistedRunStatus === 'active' ? (canForceStop
          ? tr('后台仍有遗留 Shell 作业在运行，可强制停止后再继续。')
          : tr('此对话仍在后台执行。'))
          : persistedRunStatus === 'result_pending' ? tr('后台执行结果待提交。')
            : persistedRunStatus === 'owner_unknown' ? (canForceStop
              ? tr('原执行已失联，停止遗留作业后可继续。')
              : tr('后台执行状态待核对。'))
              : tr('上一次后台执行已中断，已保存的历史仍可查看。')
      }</span></div>}
      {durableShellReason ? <div className="run-retry-bubble" role="status"><span>{durableShellReason}</span></div> : null}
      {forceStopNotice ? <div className={`run-retry-bubble stop-status ${forceStopNotice.phase}`} role="status"><span>{forceStopNotice.text}</span></div> : null}
      {canForceStop ? <div className="run-retry-bubble"><button type="button" className="btn btn-ghost btn-sm"
        disabled={forceStopRequesting} onClick={stopPersistedExecution}>{tr('强制停止后台执行')}</button></div> : null}
      {stopNotice && <div className={`run-retry-bubble stop-status ${stopNotice.phase}`} role="status"><span>{stopNotice.text}</span></div>}
      {connectionNotice ? <div className="run-retry-bubble" role="status"><span>{connectionNotice}</span></div> : null}
      {conversationFeedback?.tone === 'error' ? (
        <div className="run-error-bubble" role="alert">
          <span>{conversationFeedback.text}</span>
          <button type="button" onClick={() => setConversationFeedback(null)} aria-label={tr('关闭')}>×</button>
        </div>
      ) : null}
      {conversationFeedback?.tone === 'success' ? <div className="run-retry-bubble" role="status">
        <span>{conversationFeedback.text}</span>
        <button type="button" onClick={() => setConversationFeedback(null)} aria-label={tr('关闭')}>×</button>
      </div> : null}
      {runRetryNotice ? (
        <div className="run-retry-bubble" role="status" aria-live="polite">
          <span>运行出现问题，正在自动重试（本次错误第 {runRetryNotice.nextAttempt}/{runRetryNotice.maxAttempts} 次）</span>
        </div>
      ) : null}
      {runErrorNotice ? (
        <div className="run-error-bubble" role="alert">
          <span>{runErrorNotice.message}</span>
          <button type="button" onClick={() => setRunErrorNotice(null)} aria-label={tr("关闭运行错误提示")}>×</button>
        </div>
      ) : null}
      <ComposerMessagePanel
        sessionKey={liveSessionId || sessionId || ''}
        followUpCount={visibleFollowUpCount}
        followUpContent={<FollowUpQueue embedded user={user} messages={followUpQueue} canGuide={sessionWritable && running && !stopping}
          onGuide={(message) => { void sendGuidance(message) }}
          onRestore={restoreFollowUp}
          onRemove={(id) => removeNextTurnMessage(user, liveSessionId, id)}
          onRetry={(id) => setNextTurnMessageStatus(user, liveSessionId, id, 'queued')}
          onReorder={(id, targetId) => reorderNextTurnMessages(user, liveSessionId, id, targetId)} />}
        guidanceContent={guidancePreviewItem ? <div className="composer-guidance-preview composer-guidance-preview-embedded" aria-live="polite"><GuidanceMessage user={user} item={guidancePreviewItem} placement="current" /></div> : undefined}
        guidanceLabel={guidancePreviewItem ? guidanceTitleLabel(guidancePreviewItem) : undefined}
        guidanceDetail={guidancePreviewItem?.status === 'accepted' ? guidanceDetailLabel(guidancePreviewItem) : undefined}
      />
      </div>
      <div className="composer-input-anchor">
      {showFollowOutput && items.length > 0 ? <button className="chat-follow-output" type="button" onClick={resumeFollowingOutput}><KemoIcon name="chevronDown" size={15} />{tr("继续跟随最新回复")}</button> : null}
      <AgentComposer
        modelBar={<div className="composer-modelbar">
          <ComposerModelSelect key={`${user}:${overview?.provider?.type}:${overview?.provider?.base_url}`}
            user={user} provider={overview?.provider} disabled={running || stopping || conversationBusy} />
          <ComposerReasoningSelect key={`${user}:${overview?.provider?.model}`} control={reasoningControl} />
        </div>}
        value={draft}
        placeholder={user ? running ? tr('Enter 加入消息跟进；Ctrl+Enter 本轮引导；Alt+Enter 延迟引导…') : tr('给 kemo-agent 发送消息…') : tr('请先选择用户')}
        contextUsage={<ComposerContextUsage key={`${user}:${sessionId}`}
          snapshot={overviewMatches ? overview.context_snapshot : undefined}
          capacityTokens={overviewMatches ? overview.context.limit : undefined}
          cacheHitRate={overviewMatches && sessionId ? overview.context.usage.cache_hit_rate : undefined} />}
        running={running}
        stopping={stopping}
        disabled={!user || !sessionWritable || conversationBusy === 'edit' || conversationBusy === 'retry'}
        hasError={Boolean(runErrorNotice || uploadFeedback?.tone === 'error' || conversationFeedback?.tone === 'error')}
        commandBusy={Boolean(conversationBusy)}
        pendingFileCount={pendingUploads.length}
        uploading={uploading}
        uploadFeedback={<>
          {uploadFeedback ? <div className={`upload-feedback ${uploadFeedback.tone}`} role="status"><span>{uploadFeedback.text}</span><button type="button" onClick={() => setUploadFeedback(null)} aria-label={tr("关闭上传提示")}>×</button></div> : null}
            {pendingUploads.length ? <PendingAttachmentTray user={user} files={pendingUploads} disabled={Boolean(conversationBusy)} onRemove={(index: number) => setPendingUploads((current: PendingUploadedFile[]) => current.filter((_: PendingUploadedFile, currentIndex: number) => currentIndex !== index))} /> : null}
        </>}
        notice={editingSource ? <div className="edit-resend-banner"><span>{tr('修改后发送将替换最新一轮；取消编辑保留原对话。')}</span><button onClick={cancelEditAndResend} disabled={Boolean(conversationBusy) || uploading}>{tr('取消编辑')}</button></div> : null}
        onChange={setDraft}
        onUploadFiles={uploadFiles}
        onOpenKnowledge={() => {
          setCapabilityDrawerOpen(false)
          setKnowledgeDrawerOpen(true)
        }}
        onOpenCapabilities={() => {
          setKnowledgeDrawerOpen(false)
          setCapabilityDrawerOpen(true)
        }}
        onSlashCommand={(action: ConversationCommandAction) => {
          window.dispatchEvent(new CustomEvent<ConversationCommandAction>(CONVERSATION_COMMAND_EVENT, { detail: action }))
        }}
        onSubmit={() => {
          if (running || stopping) return queueFollowUp()
          if (editingSource) setConversationFeedback(null)
          void send(undefined, { uploadedFiles: pendingUploads, editIntegrationId: editingSource?.integrationId })
        }}
        onGuide={effectiveRunId && liveSessionId ? guideDraft : undefined}
        onStop={() => { void stopCurrentRun() }}
      />
      </div>
      <div className="composer-hint" role="group" aria-label={tr('快捷键')}>
        <span className="kbd-hint"><kbd>Enter</kbd> {running ? tr('下一轮跟进') : tr('发送')}</span>
        <span className="kbd-hint"><kbd>Shift</kbd> + <kbd>Enter</kbd> {tr('换行')}</span>
        <span className="kbd-hint"><kbd>Ctrl</kbd> + <kbd>Enter</kbd> {tr('本轮引导')}</span>
        <span className="kbd-hint"><kbd>Alt</kbd> + <kbd>Enter</kbd> {tr('延迟引导')}</span>
        <span className="kbd-hint"><kbd>Ctrl</kbd> + <kbd>K</kbd> {tr('命令面板')}</span>
      </div>
    </div>
    <KnowledgeReferenceDrawer
      open={knowledgeDrawerOpen}
      user={user}
      roots={knowledgeQuery.data?.roots ?? []}
      directories={knowledgeQuery.data?.directories ?? []}
      documents={knowledgeQuery.data?.documents ?? []}
      loading={knowledgeQuery.isLoading || knowledgeQuery.isFetching}
      error={knowledgeQuery.isError}
      onClose={() => setKnowledgeDrawerOpen(false)}
      onReference={referenceKnowledge}
      onReferenceDirectory={referenceKnowledgeDirectory}
    />
    <CapabilityReferenceDrawer
      open={capabilityDrawerOpen}
      items={capabilityItems}
      packages={packagesQuery?.data?.packages}
      loading={{
        package: packagesQuery?.isLoading,
        expand: expandsQuery.isLoading || expandsQuery.isFetching,
        skill: skillsQuery.isLoading || skillsQuery.isFetching,
        plugin: skillsQuery.isLoading || skillsQuery.isFetching,
      }}
      error={{
        package: packagesQuery?.isError,
        expand: expandsQuery.isError,
        skill: skillsQuery.isError,
        plugin: skillsQuery.isError,
      }}
      onClose={() => setCapabilityDrawerOpen(false)}
      onReference={referenceCapability}
      onPackageReference={referencePackage}
      onMaterialize={initializePackage}
    />
  </div>
)
}
