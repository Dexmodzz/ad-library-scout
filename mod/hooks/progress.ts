import type { Row } from '../types'

// Scritto da scout_ad_library.py in ~/.local/share/ad-library-scout/progress.json. Tempi in secondi.
export type Snapshot = {
  run_id: string
  run_started: number
  changed: number
  updated: number
  step: number
  step_percent: number
  step_unit: number
  detail: string
  status: string
}

export type Shown = { run: string; step: number; percent: number }

const STEPS = [
  'Apro la libreria',
  'Scorro i risultati',
  'Leggo gli screenshot',
  'Preparo i candidati',
  'Apro le landing',
  'Valuto i candidati',
  'Applico i filtri',
  'Creo il report',
]
// Peso di ogni passo nella barra e secondi tipici di ogni sua unità, da ricerche reali.
const WEIGHTS = [6, 14, 15, 28, 30, 5, 1, 1]
const PACE = [15, 5, 50, 20, 9, 20, 1, 1]
// Tra una fase e l'altra lavora Claude: il passo si ricava dallo stato.
const CLAUDE_STEP: Record<string, number> = { da_leggere: 3, dettagli_da_leggere: 4, da_classificare: 6 }

const CELLS = 24
const EIGHTHS = ' ▏▎▍▌▋▊▉'

export function bar(percent: number): string {
  const eighths = Math.round((percent / 100) * CELLS * 8)
  const full = Math.floor(eighths / 8)
  const part = eighths % 8 ? EIGHTHS[eighths % 8] : ''

  return ('█'.repeat(full) + part).padEnd(CELLS, '░')
}

function clock(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds))
  const pad = (n: number) => String(n).padStart(2, '0')

  return `${pad(Math.floor(whole / 60))}m${pad(whole % 60)}s`
}

/** La riga da mostrare ora, o null. Avanza di un passo alla volta e non torna mai indietro. */
export function next(s: Snapshot, now: number, before: Shown | null): { row: Row; shown: Shown } | null {
  const claude = CLAUDE_STEP[s.status]
  const isRunning = s.status === 'in_corso'
  const isDone = s.status === 'completato'
  const quiet = now - s.updated
  const limit = isRunning ? 60 : claude ? 900 : 20

  if (quiet > limit) {
    return null
  }

  const target = claude ?? (isDone ? STEPS.length : Math.max(1, s.step))
  const isSame = before !== null && before.run === s.run_id
  // Una ricerca appena partita si mostra dal passo 1; aprendo una sessione a metà si va al passo attuale.
  const start = now - s.run_started < 20 ? 1 : target
  const step = isSame ? Math.min(target, before.step + 1) : start
  const total = STEPS.length
  const isError = !isRunning && !isDone && !claude

  let within = 1
  if (step === target && !isDone) {
    const done = claude ? 0 : s.step_percent / 100
    const unit = claude ? 1 : s.step_unit
    const creep = isError ? 0 : 1 - Math.exp(-(now - s.changed) / PACE[step - 1]!)
    within = Math.min(0.99, done + unit * 0.95 * creep)
  }

  const passed = WEIGHTS.slice(0, step - 1).reduce((sum, w) => sum + w, 0)
  const percent = Math.max(isSame ? before.percent : 0, passed + WEIGHTS[step - 1]! * within)
  const isFinished = isDone && step === total
  const detail = step === target && !claude ? s.detail.slice(0, 48) : ''
  const end = isRunning || claude ? now : s.updated

  return {
    row: {
      text: isError ? `[${step}/${total}] Ricerca interrotta` : `[${step}/${total}] ${isFinished ? 'Completato' : STEPS[step - 1]}`,
      bar: bar(percent),
      tail: `${String(Math.floor(percent)).padStart(3)}%  ${clock(end - s.run_started)}${detail ? `  ${detail}` : ''}`,
      tone: isError ? 'error' : isFinished ? 'done' : 'run',
    },
    shown: { run: s.run_id, step, percent },
  }
}
