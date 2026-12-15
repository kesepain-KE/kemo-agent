import { Current, closeOverlays } from './shared.js'
import { renderSenseContent, renderExpandContent } from './modules.js'
export { toast } from './shared.js'

const sections = {
  '/sense': renderSenseContent, '/expand': renderExpandContent,
}

export function renderSection(section, ctx, data) {
  return sections[section](ctx, data)
}

export function disposeReferencePage(ctx) {
 ctx.active = false;
 if (Current === ctx) {
  closeOverlays({ preserveIndependent: true });
  document.querySelectorAll('.menu').forEach(el => el.remove());
 }
}
