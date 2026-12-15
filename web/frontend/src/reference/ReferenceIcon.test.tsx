import { render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
import { KemoIcon, ReferenceIcon } from '../components/KemoIcon'
import { icon } from './icons.js'

it('uses the same local artwork and motion parts in React and the reference pages', () => {
  const { container } = render(<ReferenceIcon name="knowledge" small />)
  const template = document.createElement('template')
  template.innerHTML = icon('knowledge', 'icon-sm')
  const actual = container.querySelector('svg')
  const legacy = template.content.querySelector('svg')

  expect(actual).toHaveClass('icon-sm', 'ki-anim-book')
  expect(actual).toHaveAttribute('aria-hidden', 'true')
  expect(actual?.innerHTML).toBe(legacy?.innerHTML)
})

it('keeps labeled state icons accessible and uses the file glyph for unknown names', () => {
  const { container } = render(<>
    <KemoIcon name="star" size={12} label="已收藏" filled />
    <KemoIcon name="constructor" />
  </>)
  expect(screen.getByRole('img', { name: '已收藏' })).toHaveAttribute('data-icon-filled', 'true')
  expect(container.querySelector('.ki-anim-file .ki-file-fold')).not.toBeNull()
})
