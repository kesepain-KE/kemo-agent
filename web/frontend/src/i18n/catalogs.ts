import { archivePreviewMessages } from './archivePreview'
import { profileControlsMessages } from './profileControls'
import { chatHistoryMessages } from './chatHistory'
import { chatWidgetsMessages } from './chatWidgets'
import { runtimeSettingsMessages } from './runtimeSettings'
import { contextPanelMessages } from './contextPanel'
import { workspaceControlMessages } from './workspaceControls'
import { accessMessages } from './access'
import { coreMessages } from './core'
import { appearanceMessages } from './appearance'
import { workspaceMessages } from './workspace'
import { backgroundMessages } from './background'
import { workbenchMessages } from './workbench'
import { agentDetailMessages } from './agentDetails'
import { conversationRecordMessages } from './conversationRecords'
import { historyMarkMessages } from './historyMarks'
import { scratchMessages } from './scratch'
import { agentBudgetMessages } from './agentBudgets'
import { presenceDispatchMessages } from './presenceDispatch'
import { interfaceMessages } from './interface'
import { pageMessages } from './pages'
import { settingsMessages } from './settings'
import { advancedSettingsMessages } from './advancedSettings'
import { moduleWorkbenchMessages } from './moduleWorkbench'
import { decisionMessages } from './decisions'
import { marketMessages } from './market'

export const catalogs = [archivePreviewMessages, profileControlsMessages, chatHistoryMessages, chatWidgetsMessages, runtimeSettingsMessages, contextPanelMessages, accessMessages, workspaceControlMessages, coreMessages, appearanceMessages, workspaceMessages, backgroundMessages, workbenchMessages, agentDetailMessages, conversationRecordMessages, historyMarkMessages, scratchMessages, agentBudgetMessages, presenceDispatchMessages, interfaceMessages, pageMessages, settingsMessages, advancedSettingsMessages, moduleWorkbenchMessages, decisionMessages, marketMessages]

export const messages = new Map(
  catalogs.flatMap((group) => group.trim().split('\n').map((row) => {
    const [source, ...translations] = row.split('|')
    return [source, translations] as const
  })),
)
