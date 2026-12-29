// Sisyphus Memory — OpenCode V2 local plugin
// Injects relevant long-term memory (<sisyphus_context>) into system instructions.
// Only recomputes on a NEW user message; tool-driven continuations reuse the cached
// result so the memory context stays present throughout the whole agent loop.

import { spawn } from "node:child_process";
import os from "node:os";
import path from "node:path";

const DEFAULT_PYTHON = process.platform === "darwin"
  ? "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
  : "python3";

function runHook({ pythonBin, pythonPath, memoryDir, timeoutMs, payload }) {
  return new Promise((resolve) => {
    let child;
    try {
      const env = {
        ...process.env,
        PYTHONPATH: pythonPath
          ? pythonPath + (process.env.PYTHONPATH ? path.delimiter + process.env.PYTHONPATH : "")
          : process.env.PYTHONPATH || "",
        SISYPHUS_MEMORY_DIR: memoryDir,
      };
      child = spawn(pythonBin, ["-m", "sisyphus.server.hook_context"], {
        env,
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch {
      resolve("");
      return;
    }

    let stdout = "";
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };

    const timer = setTimeout(() => {
      try { child.kill("SIGKILL"); } catch {}
      finish("");
    }, timeoutMs);

    child.stdout.on("data", (chunk) => {
      stdout += chunk.toString("utf8");
      if (stdout.length > 256 * 1024) {
        try { child.kill("SIGKILL"); } catch {}
        finish("");
      }
    });
    child.stderr.on("data", () => {});
    child.on("error", () => finish(""));
    child.on("close", () => {
      try {
        const parsed = JSON.parse(stdout.trim());
        finish(typeof parsed.context === "string" ? parsed.context : "");
      } catch {
        finish("");
      }
    });

    try {
      child.stdin.on("error", () => {});
      child.stdin.write(JSON.stringify(payload));
      child.stdin.end();
    } catch {
      finish("");
    }
  });
}

export default {
  id: "sisyphus-memory",
  async setup(ctx) {
    const options = ctx.options || {};
    const pythonBin = options.pythonBin || DEFAULT_PYTHON;
    const pythonPath = options.pythonPath || "";
    const memoryDir = options.memoryDir || path.join(os.homedir(), ".omo", "memory");
    const timeoutMs = typeof options.timeoutMs === "number" ? options.timeoutMs : 5000;
    const defaultCwd = (ctx.location && ctx.location.directory) || process.cwd();

    // sessionID -> { msgId, promise: Promise<string> }
    const sessionCache = new Map();

    await ctx.session.hook("context", async (event) => {
      try {
        const messages = Array.isArray(event.messages) ? event.messages : [];
        let lastIdx = -1;
        for (let i = messages.length - 1; i >= 0; i -= 1) {
          const m = messages[i];
          if (m && m.type === "user" && typeof m.text === "string" && m.text.trim()) {
            lastIdx = i;
            break;
          }
        }
        if (lastIdx === -1) return;

        const userMsg = messages[lastIdx];
        const sessionID = event.sessionID || "default";
        const cached = sessionCache.get(sessionID);

        let promise;
        if (cached && cached.msgId === userMsg.id) {
          promise = cached.promise;
        } else {
          let prevUserMessage = "";
          for (let i = lastIdx - 1; i >= 0; i -= 1) {
            const m = messages[i];
            if (m && m.type === "user" && typeof m.text === "string") {
              prevUserMessage = m.text;
              break;
            }
          }
          promise = runHook({
            pythonBin,
            pythonPath,
            memoryDir,
            timeoutMs,
            payload: {
              session_id: sessionID,
              query: userMsg.text,
              prev_user_message: prevUserMessage,
              cwd: defaultCwd,
            },
          });
          sessionCache.set(sessionID, { msgId: userMsg.id, promise });
          if (sessionCache.size > 500) {
            const firstKey = sessionCache.keys().next().value;
            sessionCache.delete(firstKey);
          }
        }

        const block = await promise;
        if (block && Array.isArray(event.system)) {
          // Avoid pushing the exact same block twice if another hook re-runs in-process.
          const already = event.system.some(
            (part) => part && typeof part.text === "string" && part.text.includes(block.slice(0, 80))
          );
          if (!already) {
            event.system.push({ type: "text", text: block });
          }
        }
      } catch {
        // Never break model requests because of memory retrieval.
      }
    });
  },
};
