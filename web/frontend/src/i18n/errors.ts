import { t } from './index'

const errors = new Map(Object.entries({
  authentication_required: '请先登录',
  invalid_credentials: '认证信息无效',
  host_not_allowed: '请求主机或来源不在允许范围内',
  origin_not_allowed: '请求主机或来源不在允许范围内',
  auth_limiter_saturated: '认证请求过多，请稍后再试',
  auth_rate_limited: '认证请求过多，请稍后再试',
  auth_method_disabled: '该登录方式未启用',
  auth_stage_required: '请先验证访问令牌',
  local_auth_required: '仅允许本机访问',
  user_scope_denied: '只能访问已授权的用户档案',
  owner_required: '此操作需要主人权限',
  credential_in_chat: '消息可能含有凭据，请移除后重试。密钥请通过专用配置入口填写。',
  missing_final_answer: '上游未返回有效的最终答复',
  stream_interrupted: '响应流中断',
  request_too_large: '请求过大',
}))

export function describeError(code: unknown, message: string) {
  const source = typeof code === 'string' && errors.get(code)
  if (!source) return message
  const translated = t(source)
  return translated === source && message ? message : translated
}
