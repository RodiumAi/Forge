"use client";

/**
 * The model a chat message runs on, shared by every project kind (app, site,
 * slides, codelab, design system) and by the home composer.
 *
 * The choice lives in `localStorage` under one key, so a model picked on the
 * home carries into the first message of the new project. `Auto` (the platform
 * default) is the absence of a choice.
 *
 * Who may choose is decided by the API (`GET /auth/forge/models`): a Forge plan
 * with model choice lists the models of its tiers; a BYOK account (its own key
 * pays, no plan) lists the models its key can reach among the ones Forge allows.
 * The server also ignores a `model` the account may not use, so sending the stored
 * choice is always safe: `requestModel()` is what every message carries.
 */

import { useCallback, useEffect, useState } from "react";

import { api, getToken } from "@/lib/api";
import { useForgeStatus } from "@/lib/forge-status";

export const CHAT_MODEL_KEY = "forge.chatModel";

export type ModelChoice = { slug: string; label: string; provider?: string | null };

type ModelList = { selectable: boolean; ownKey: boolean; models: ModelChoice[] };

export function readStoredChatModel(): string {
  try {
    return localStorage.getItem(CHAT_MODEL_KEY) || "auto";
  } catch {
    return "auto";
  }
}

export function storeChatModel(slug: string): void {
  try {
    localStorage.setItem(CHAT_MODEL_KEY, slug);
  } catch {
    /* private mode: the choice still applies to this page */
  }
}

/** The `model` field of a message, or `undefined` for Auto. Read at send time. */
export function requestModel(): string | undefined {
  const stored = readStoredChatModel();
  return stored && stored !== "auto" ? stored : undefined;
}

/** `{ model }` to spread into a message body when the user picked one. */
export function modelField(): { model?: string } {
  const model = requestModel();
  return model ? { model } : {};
}

let flight: Promise<ModelList | null> | null = null;
let cached: { at: number; list: ModelList } | null = null;
/** A list is reused this long: the home, the composer and the editors all ask on load. */
const LIST_TTL_MS = 30_000;

/** The models the account may pick, or `null` when the API could not answer. */
export function loadChatModels(force = false): Promise<ModelList | null> {
  if (!force && cached && Date.now() - cached.at < LIST_TTL_MS) return Promise.resolve(cached.list);
  if (!flight) {
    flight = api<{ selectable?: boolean; own_key?: boolean; models?: ModelChoice[] }>("/auth/forge/models", { retries: 0 })
      .then((body) => {
        const list: ModelList = { selectable: Boolean(body.selectable), ownKey: Boolean(body.own_key), models: body.models || [] };
        cached = { at: Date.now(), list };
        return list;
      })
      .catch(() => null)
      .finally(() => {
        flight = null;
      });
  }
  return flight;
}

/** Forget the list (a key or a plan changed). */
export function resetChatModels(): void {
  cached = null;
}

export type ChatModelState = {
  /** The API lists models for this account: show the picker. */
  pickable: boolean;
  /** A Forge plan without model choice: Auto only, with an upgrade note. */
  locked: boolean;
  /** BYOK: the account's own key pays, so there is no plan to upgrade. */
  ownKey: boolean;
  models: ModelChoice[];
  /** `auto` or a slug present in `models`. */
  value: string;
  /** The first answer (or the failure to get one) is in. */
  settled: boolean;
  choose: (slug: string) => void;
};

/**
 * Model choice for a chat. `locked` accounts never ask; everyone else asks the
 * API once and trusts its `selectable` and list. A stored model that is no longer
 * offered goes back to Auto, but a list that could not be fetched changes nothing.
 */
export function useChatModel(): ChatModelState {
  const forge = useForgeStatus();
  const entitlements = forge?.entitlements ?? null;
  const locked = Boolean(entitlements) && !entitlements?.model_selection;
  const [list, setList] = useState<ModelList | null>(null);
  const [value, setValue] = useState("auto");
  const [settled, setSettled] = useState(false);

  useEffect(() => setValue(readStoredChatModel()), []);

  useEffect(() => {
    // Signed out (the landing): nothing to ask, and a 401 would sign the page out.
    if (locked || !getToken()) {
      setList(null);
      setSettled(true);
      return;
    }
    let alive = true;
    void loadChatModels().then((next) => {
      if (!alive) return;
      setSettled(true);
      if (!next) return;
      setList(next);
      const stored = readStoredChatModel();
      if (stored !== "auto" && !(next.selectable && next.models.some((m) => m.slug === stored))) {
        storeChatModel("auto");
        setValue("auto");
      }
    });
    return () => {
      alive = false;
    };
  }, [locked]);

  const choose = useCallback((slug: string) => {
    setValue(slug);
    storeChatModel(slug);
  }, []);

  const models = list?.selectable ? list.models : [];
  return {
    pickable: Boolean(list?.selectable) && models.length > 0,
    locked,
    ownKey: Boolean(list?.ownKey),
    models,
    // Until the list is in (or when it could not be fetched) the stored choice is shown as is.
    value: list && value !== "auto" && !models.some((m) => m.slug === value) ? "auto" : value,
    settled,
    choose,
  };
}
