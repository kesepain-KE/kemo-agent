import { Component, type ReactNode } from 'react'
import { t } from '../i18n'

// A malformed preview must not tear down the stream owner or the composer.
export class RenderBoundary extends Component<{ children: ReactNode; fallback?: ReactNode }> {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }

  render() {
    if (!this.state.failed) return this.props.children
    return this.props.fallback ?? <div role="alert" className="history-page-status">
      {t('显示失败')}{' '}
      <button type="button" className="btn btn-outline btn-sm" onClick={() => this.setState({ failed: false })}>
        {t('重试')}
      </button>
    </div>
  }
}
