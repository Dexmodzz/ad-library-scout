export type Row = { text: string; bar: string; tail: string; tone: 'run' | 'done' | 'error' }

declare module 'claude-code' {
  interface PluginState {
    'ad-library-progress': { row: Row | null }
  }
}
