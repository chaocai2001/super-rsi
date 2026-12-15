import { spawn } from "node:child_process"

const command = __SUPER_RSI_COMMAND__

export const SuperRSIPlugin = async () => ({
  event: async ({ event } = {}) => {
    if (!event || event.type !== "session.idle" || process.env.SUPER_RSI_WORKER === "1") return
    const sessionID = event.properties?.sessionID || event.properties?.sessionId
    if (!sessionID) return
    const payload = JSON.stringify({
      hook_event_name: "SessionEnd",
      session_id: sessionID,
    })
    const child = spawn(command[0], [...command.slice(1), payload], {
      detached: true,
      stdio: "ignore",
      env: process.env,
    })
    child.on("error", () => {})
    child.unref()
  },
})

export default SuperRSIPlugin
