import { t } from '../../i18n'

const labels: Record<string, string> = {
  queued: '排队中', running: '执行中', waiting_children: '等待子任务', merging: '汇总结果',
  completed: '已完成', limited: '受限结束', failed: '失败', cancelling: '取消收尾中', cancelled: '已取消',
  interrupted: '已中断', timed_out: '超时停止', timed_out_running: '超时停止中',
  tool_limit: '工具额度停止',
  model_request: '请求模型', tool_running: '执行工具', tool_finished: '工具已返回',
  preparing: '准备执行', retrying: '正在重试', validating: '校验结果',
  dispatching: '分派子任务',
  started: '开始执行', partial: '部分完成', blocked: '受阻',
  duplicate_reused: '复用已有结果', retry_reuse_blocked: '重试复用已阻止',
  result_too_large: '结果超出限制', temporarily_unavailable: '工具暂不可用',
  recovery_blocked: '恢复已阻止',
}
export function agentStatus(status: string) { return t(labels[status] || status) }
