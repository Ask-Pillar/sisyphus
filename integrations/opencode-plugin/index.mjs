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

function getUserText(m) {
  if (!m || typeof m !== "object") return "";
  if (m.synthetic === true || m.type === "synthetic") return "";
  const isUser = m.role === "user" || m.type === "user";
  if (!isUser) return "";

  if (typeof m.text === "string" && m.text.trim()) return m.text;

  const content = m.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part.text === "string") return part.text;
        return "";
      })
      .filter(Boolean)
      .join("\n");
  }
  if (content && Array.isArray(content.parts)) {
    return content.parts.map((p) => (p && typeof p.text === "string" ? p.text : "")).filter(Boolean).join("\n");
  }
  if (Array.isArray(m.parts)) {
    return m.parts.map((p) => (p && typeof p.text === "string" ? p.text : "")).filter(Boolean).join("\n");
  }
  return "";
}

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

function getAssistantText(m) {
  if (!m || typeof m !== "object") return "";
  if (m.synthetic === true || m.type === "synthetic") return "";
  const isAssistant = m.role === "assistant" || m.type === "assistant";
  if (!isAssistant) return "";
  if (typeof m.text === "string" && m.text.trim()) return m.text;
  const content = m.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && part.type === "text" && typeof part.text === "string") return part.text;
        return "";
      })
      .filter(Boolean)
      .join("\n");
  }
  return "";
}

const ARCHIVE_WINDOW = 30;

// Compact view for the Python archiving backend: visible text only, no tool/reasoning noise.
function compactMessages(messages) {
  const out = [];
  for (const m of messages) {
    if (!m || typeof m !== "object") continue;
    const type = m.type;
    if (type === "idle" || m.idle === true) { out.push({ type: "idle" }); continue; }
    if (m.synthetic === true || type === "synthetic") continue;
    const isUser = m.role === "user" || type === "user";
    if (isUser) {
      const text = getUserText(m);
      if (text && text.trim()) {
        out.push({ id: m.id, role: "user", type: "user", text: text.slice(0, 4000), ...(m.time ? { time: m.time } : {}) });
      }
      continue;
    }
    const isAssistant = m.role === "assistant" || type === "assistant";
    if (isAssistant) {
      const text = getAssistantText(m);
      if (m.id || text) {
        out.push({
          id: m.id, role: "assistant", type: "assistant", text: text.slice(0, 4000),
          ...(m.finish ? { finish: m.finish } : {}),
          ...(m.time ? { time: m.time } : {}),
        });
      }
    }
  }
  return out.length > ARCHIVE_WINDOW ? out.slice(-ARCHIVE_WINDOW) : out;
}

function messageSignature(compact) {
  return compact.map((m) => `${m.id || ""}:${m.role || m.type || ""}:${(m.text || "").length}`).join(",");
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

    // sessionID -> { cacheKey, promise: Promise<string> }
    const sessionCache = new Map();

    await ctx.session.hook("context", async (event) => {
      try {
        const messages = Array.isArray(event.messages) ? event.messages : [];
        let lastIdx = -1;
        let lastText = "";
        for (let i = messages.length - 1; i >= 0; i -= 1) {
          const text = getUserText(messages[i]);
          if (text && text.trim()) {
            lastIdx = i;
            lastText = text;
            break;
          }
        }
        if (lastIdx === -1) return;

        const userMsg = messages[lastIdx];
        const sessionID = event.sessionID || "default";
        const msgKey = String(userMsg.id || lastIdx) + ":" + lastText.length;
        const compact = compactMessages(messages);
        const cacheKey = msgKey + "|" + messageSignature(compact);
        const cached = sessionCache.get(sessionID);

        let promise;
        if (cached && cached.cacheKey === cacheKey) {
          promise = cached.promise;
        } else {
          let prevUserMessage = "";
          for (let i = lastIdx - 1; i >= 0; i -= 1) {
            const text = getUserText(messages[i]);
            if (text && text.trim()) {
              prevUserMessage = text;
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
              query: lastText,
              prev_user_message: prevUserMessage,
              cwd: defaultCwd,
              ...(compact.length > 0 ? { messages: compact } : {}),
            },
          });
          sessionCache.set(sessionID, { cacheKey, promise });
          if (sessionCache.size > 500) {
            const firstKey = sessionCache.keys().next().value;
            sessionCache.delete(firstKey);
          }
        }

        const block = await promise;
        if (block && Array.isArray(event.system)) {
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
