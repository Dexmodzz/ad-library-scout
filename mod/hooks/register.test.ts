import { expect, mock, test } from 'claude-code/testing'

import { bar, next } from './progress'
import type { Shown, Snapshot } from './progress'

const BASE: Snapshot = {
  run_id: 'a', run_started: 1000, changed: 1000, updated: 1000, step: 1, step_percent: 0,
  step_unit: 1, detail: 'con firefox', status: 'in_corso',
}

test('parte da 1/8, passa per ogni passo e non torna indietro', () => {
  let shown: Shown | null = null
  let percent = -1
  // La libreria si apre in 4 secondi, poi parte una fase già più avanti.
  const seen: string[] = []
  for (let t = 1000; t < 1012; t++) {
    const one: NonNullable<ReturnType<typeof next>> = next({ ...BASE, updated: t, step: t < 1004 ? 1 : 4 }, t, shown)!
    seen.push(one.row.text.slice(0, 5))
    expect(one.shown.percent >= percent).toBe(true)
    percent = one.shown.percent
    shown = one.shown
  }
  expect(seen.slice(0, 8)).toEqual(['[1/8]', '[1/8]', '[1/8]', '[1/8]', '[2/8]', '[3/8]', '[4/8]', '[4/8]'])
  expect(next(BASE, 1000, null)!.row.text).toBe('[1/8] Apro la libreria')
})

test('tra le fasi mostra il lavoro di Claude', () => {
  const s = { ...BASE, run_started: 0, status: 'da_leggere', step: 2, step_percent: 100 }
  expect(next(s, 1010, null)!.row.text).toBe('[3/8] Leggo gli screenshot')
  expect(next({ ...s, status: 'da_classificare' }, 1010, null)!.row.text).toBe('[6/8] Valuto i candidati')
})

test('fine, errore e ricerca abbandonata', () => {
  const s = { ...BASE, run_started: 0, step: 8, step_percent: 100, status: 'completato' }
  const done = next(s, 1005, null)!
  expect(done.row.text).toBe('[8/8] Completato')
  expect(done.row.tail.startsWith('100%')).toBe(true)
  expect(next(s, 1030, null)).toBe(null)
  expect(next({ ...s, status: 'blocked_403' }, 1005, null)!.row.tone).toBe('error')
  expect(next(BASE, 1100, null)).toBe(null)
})

test('la barra ha sempre la stessa larghezza', () => {
  for (let p = 0; p <= 100; p++) expect([...bar(p)].length).toBe(24)
})

test('la riga compare sopra il prompt e legge il file', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 })
  mock.env(on, { HOME: '/casa' })
  mock.store(on)
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('fs.exists', () => ({ value: true }))
  on('fs.read', (_, e) => {
    expect(e.path).toBe('/casa/.local/share/ad-library-scout/progress.json')
    return { value: JSON.stringify({ ...BASE, updated: clock.now() / 1000 }) }
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await clock.advance(1000)
  const ui = await $.ui.mount({
    plugin: 'ad-library-progress', component: 'AbovePrompt', surface: 'terminal', props: { hasSurvey: false },
  } as never)
  expect(await (ui as any).find({ type: 'Text', text: /\[1\/8\]/ })).toBeDefined()
  await clock.advance(3000)
  expect(await (ui as any).find({ type: 'Text', text: /\[1\/8\] Apro la libreria/ })).toBeDefined()
  await (ui as any).unmount()
})
