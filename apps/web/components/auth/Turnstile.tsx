"use client";

/**
 * Cloudflare Turnstile for the local account forms.
 *
 * The site key comes from `/auth/features`, so one API setting turns the check
 * on for both sides. Without it nothing is drawn and nothing is required.
 * A token works once: call `reset()` after every submit.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "@/lib/api";

const SCRIPT_URL = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";

type TurnstileApi = {
  render: (el: HTMLElement, options: Record<string, unknown>) => string;
  remove: (id: string) => void;
};

declare global {
  interface Window {
    turnstile?: TurnstileApi;
  }
}

let scriptPromise: Promise<void> | null = null;

function loadScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  scriptPromise ??= new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = SCRIPT_URL;
    script.async = true;
    script.onload = () => resolve();
    script.onerror = () => {
      scriptPromise = null;
      script.remove();
      reject(new Error("turnstile"));
    };
    document.head.appendChild(script);
  });
  return scriptPromise;
}

function Widget({ siteKey, onToken }: { siteKey: string; onToken: (token: string | null) => void }) {
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let cancelled = false;
    let id: string | null = null;
    void loadScript()
      .then(() => {
        if (cancelled || !box.current || !window.turnstile) return;
        id = window.turnstile.render(box.current, {
          sitekey: siteKey,
          callback: (token: string) => onToken(token),
          "expired-callback": () => onToken(null),
          "error-callback": () => onToken(null),
        });
      })
      .catch(() => onToken(null));
    return () => {
      cancelled = true;
      if (id && window.turnstile) window.turnstile.remove(id);
    };
  }, [siteKey, onToken]);

  return <div ref={box} style={{ minHeight: 65 }} />;
}

export function useTurnstile() {
  const [siteKey, setSiteKey] = useState<string | null>(null);
  const [probed, setProbed] = useState(false);
  const [token, setToken] = useState<string | null>(null);
  const [round, setRound] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const features = await api<{ turnstile_site_key?: string | null }>("/auth/features");
        if (!cancelled) setSiteKey(features.turnstile_site_key || null);
      } catch {
        // The server still decides: a request without a token is refused there.
      } finally {
        if (!cancelled) setProbed(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const reset = useCallback(() => {
    setToken(null);
    setRound((n) => n + 1);
  }, []);

  return {
    /** False while a required check is not solved yet. */
    ready: probed && (!siteKey || token !== null),
    token,
    reset,
    required: Boolean(siteKey),
    probed,
    widget: siteKey ? <Widget key={round} siteKey={siteKey} onToken={setToken} /> : null,
  };
}
