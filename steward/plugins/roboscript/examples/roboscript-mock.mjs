// Keyless model replies drive the real DSH CLI and the public Mock judge.
import { runCalls } from './roboscript-driver.mjs'

const rationale = { stage: 'demo', scene: 'Mock robot at rest', progress: 'state read', plan: 'hold still' }
runCalls(process.argv[2], [
  ['get_robot_state', {}], ['hold', { rationale, steps: 3 }], ['finish', { note: 'complete' }],
], 'Read robot state, hold for three steps and finish.')
console.log('DSH executed get_robot_state, hold and finish through the episode MCP endpoint.')
