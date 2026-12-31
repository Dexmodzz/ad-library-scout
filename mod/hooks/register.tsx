import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import { next as advance } from './progress'
import type { Shown, Snapshot } from './progress'
import type { Row } from '../types'

const row = atom({ plugin: 'ad-library-progress', key: 'row' } as const, null)
const COLOR = { run: 'claude', done: 'success', error: 'error' } as const

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const path = `${await $.env.get('HOME')}/.local/share/ad-library-scout/progress.json`
    let shown: Shown | null = null
    let last = ''

    $.clock.every(1000, async () => {
      let current: Row | null = null
      try {
        if (await $.fs.exists(path)) {
          const snapshot = JSON.parse(await $.fs.read(path)) as Snapshot
          const step = advance(snapshot, (await $.clock.now()) / 1000, shown)
          current = step?.row ?? null
          shown = step?.shown ?? shown
        }
      } catch {
        return // file a metà scrittura: si riprova tra un secondo
      }
      const text = JSON.stringify(current)
      if (text !== last) {
        last = text
        await update($, row, () => current)
      }
    })

    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const current = await read($, row)
    if (current === null) {
      return next(e)
    }
    const { Box, Text } = $.ui.resolve(e)

    return (
      <Box gap={1}>
        <Text bold>{current.text.padEnd(31)}</Text>
        <Text color={COLOR[current.tone]}>{current.bar}</Text>
        <Text dimColor>{current.tail}</Text>
      </Box>
    )
  })
}
