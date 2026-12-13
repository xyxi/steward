// The replies for each DSH turn use only measurements and IDs from earlier Ego tool results.
// All three native DSH sessions share the same server-issued RoboScript episode bearer.
import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { runCalls } from './roboscript-driver.mjs'

const report = process.argv[2], output = dirname(report)
const [summary, rgbd] = runCalls(join(output, 'sense'), [
  ['ego_summary', {}], ['ego_rgbd', {}],
], 'Read the current Ego state and capture the head camera.')
const { x, y, yawDeg } = JSON.parse(summary).self
assert.ok([x, y, yawDeg].every(Number.isFinite))
// DSH appends an image marker to the rendered text of a multimodal result.
assert.match(rgbd, /"name":\s*"head_camera"/)
assert.match(rgbd, /"frame":\s*"odometry"/)
assert.match(rgbd, /"depth":\s*\{/)
const [predicted] = runCalls(join(output, 'predict'), [
  ['ego_predict', { skill: 'navigate', x, y, yaw: yawDeg * Math.PI / 180 + 0.45 }],
], 'Predict an in-place turn of 0.45 radians.')
const prediction = JSON.parse(predicted)
assert.ok(prediction.withinRiskLimit && prediction.id)
const rationale = { stage: 'demo', scene: 'public kitchen', progress: 'prediction accepted', plan: 'rotate in place' }
const [executed, finished] = runCalls(join(output, 'execute'), [
  ['ego_execute', { prediction: prediction.id, rationale }], ['finish', { note: 'rotation complete' }],
], 'Execute the accepted prediction and finish the episode.')
const receipt = JSON.parse(executed)
assert.ok(receipt.ok && receipt.prediction === prediction.id && receipt.steps_used === 1)
assert.match(finished, /Finished/)
writeFileSync(report, JSON.stringify({ calls: [
  { name: 'ego_predict', result: { data: prediction } }, { name: 'ego_execute', result: receipt },
], camera: 'head_camera' }, null, 2))
