"use client";

import { useEffect } from "react";
import { ChatEngine } from "@/components/chat/chat-engine";
import { ConversationBar } from "@/components/chat/conversation-bar";
import { PegasusLogo } from "@/components/ui/pegasus-logo";
import { useThemeStore, applyTheme } from "@/lib/stores/theme-store";
import { useNotebookContextStore } from "@/lib/stores/notebook-context-store";

/**
 * Full-screen PegasusAI Chat, no studio chrome — embedded as an iframe panel
 * inside JupyterLab (same origin, so the gateway session and /api calls work).
 * The labextension postMessages the focused notebook path so chat is
 * notebook-aware: the OpenCode engine names it on every prompt. There is no
 * on-page toggle for that any more (@-mentions replaced the checkbox), but the
 * handshake must stay, or the path is never known at all.
 */
export default function ChatEmbedPage() {
  const theme = useThemeStore((s) => s.theme);
  const setActiveNotebookPath = useNotebookContextStore(
    (s) => s.setActiveNotebookPath
  );

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.origin !== window.location.origin) return;
      if (e.data?.type === "pegasusai:active-notebook") {
        setActiveNotebookPath(e.data.path || null);
      }
    };
    window.addEventListener("message", onMessage);
    if (window.parent !== window) {
      window.parent.postMessage(
        { type: "pegasusai:ready" },
        window.location.origin
      );
    }
    return () => window.removeEventListener("message", onMessage);
  }, [setActiveNotebookPath]);

  return (
    <div className="flex h-screen flex-col bg-base">
      <div className="flex items-center gap-2 border-b border-line bg-surface px-3 py-2">
        <span className="flex shrink-0 items-center gap-1.5 text-sm font-semibold text-fg">
          <PegasusLogo size={20} />
          <span className="hidden sm:inline">PegasusAI</span>
        </span>
        <ConversationBar />
      </div>
      <ChatEngine />
    </div>
  );
}
