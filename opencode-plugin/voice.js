// OpenCode plugin: speak assistant replies aloud via the tts-amd voice stack.
// Installed by scripts/install-voice.sh into ~/.config/opencode/plugin/.
// Gates:
//   - OPENCODE_TTS_DISABLE=1 disables the plugin for that opencode process
//     (the shared summarizer server in scripts/llm.sh sets this to prevent
//     the plugin speaking its own summarization calls — infinite loop).
//   - Sessions titled "voicemode-internal..." are skipped for the same reason.
//   - Subagent/child sessions (parentID set) are skipped.
//   - A session marked private (scripts/agent-registry.sh private, or
//     launched with IGNIS_PRIVATE=1) is tracked as a lifecycle only: no
//     reply text is stored and nothing is spoken.
//   - agentspeak itself honours the global `voicemode on|off` toggle.

import { existsSync } from "node:fs";

const AGENTSPEAK = "/var/mnt/hdd/tts-amd/agentspeak";
const REGISTRY = "/var/mnt/hdd/tts-amd/scripts/agent-registry.sh";
const PRIVATE_DIR = "/var/mnt/hdd/tts-amd/.voice/agents/private";

export const VoiceSpeakPlugin = async ({ client, $ }) => {
  if (process.env.OPENCODE_TTS_DISABLE) return {};
  const spoken = new Set();

  return {
    event: async ({ event }) => {
      try {
        if (event.type !== "message.updated") return;
        const info = event.properties.info;
        if (info.role !== "assistant" || !info.time?.completed) return;
        if (info.error) return;
        if (spoken.has(info.id)) return;
        spoken.add(info.id);

        // Only speak top-level sessions, and never our own internal LLM calls.
        const s = await client.session.get({ path: { id: info.sessionID } });
        if (!s.data || s.data.parentID) return;
        if ((s.data.title || "").startsWith("voicemode-internal")) return;

        const m = await client.session.message({
          path: { id: info.sessionID, messageID: info.id },
        });
        const text = (m.data?.parts ?? [])
          .filter((p) => p.type === "text" && !p.synthetic && !p.ignored)
          .map((p) => p.text)
          .join("\n")
          .trim();
        if (!text) return;

        // OPENCODE_TTS_DISABLE gates the whole plugin at load; IGNIS_PRIVATE
        // marks this opencode process's sessions instead, so they are still
        // tracked (the panel shows them) but never quoted or spoken. The mark
        // is durable once written — clearing it is an explicit act.
        const mark = `${PRIVATE_DIR}/opencode-${info.sessionID.replace(/\//g, "_")}`;
        if (process.env.IGNIS_PRIVATE === "1" && !existsSync(mark)) {
          await $`${REGISTRY} private opencode ${info.sessionID} on`
            .quiet()
            .nothrow();
        }
        const isPrivate =
          process.env.IGNIS_PRIVATE === "1" || existsSync(mark);

        // Track the session in the machine-wide agent registry (read by Ignis).
        const dir = s.data.directory || "";
        if (isPrivate) {
          await $`${REGISTRY} upsert opencode ${info.sessionID} ${"dir=" + dir} ${"status=idle"}`
            .quiet()
            .nothrow();
          return;
        }
        await $`${REGISTRY} upsert opencode ${info.sessionID} ${"dir=" + dir} ${"status=idle"} ${"last_message=" + text.slice(0, 400)}`
          .quiet()
          .nothrow();

        // Fire and forget via setsid -f: the 20-30s TTS pipeline must not
        // block the event bus, and must survive short-lived `opencode run`
        // processes exiting right after the reply.
        await $`setsid -f ${AGENTSPEAK} --source opencode -- ${text}`
          .quiet()
          .nothrow();
      } catch {
        // Never let voice errors disturb the session.
      }
    },
  };
};
