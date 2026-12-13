// Reuse Steward's receipt policy on the MCP name exported by this profile.
import { reviewExecution } from '@steward/dsh-robot-safety'

export const name = 'roboscript-receipt-safety'
export const inject = ['tools', 'ego']
const execute = 'mcp__rs__ego_execute'

export function apply(ctx, config) {
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (exec.name !== execute) return next()
    const mapped = { ...exec, name: 'skill_run', arguments: { receipt: exec.arguments?.prediction } }
    return (await reviewExecution(ctx.ego, mapped, config.maxRisk)) ?? next()
  })
  ctx.tools.guard(exec => {
    if (exec.name === execute && !exec.arguments?.prediction) return 'ego_execute needs a prediction'
  })
}
