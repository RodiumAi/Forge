import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api, getToken } from "@/lib/api";
import {
  CHAT_MODEL_KEY,
  modelField,
  readStoredChatModel,
  requestModel,
  resetChatModels,
  storeChatModel,
  useChatModel,
} from "@/lib/chat-model";
import { useForgeStatus } from "@/lib/forge-status";

vi.mock("@/lib/api", () => ({ api: vi.fn(), getToken: vi.fn() }));
vi.mock("@/lib/forge-status", () => ({ useForgeStatus: vi.fn() }));

const apiMock = vi.mocked(api);
const tokenMock = vi.mocked(getToken);
const statusMock = vi.mocked(useForgeStatus);

const MODELS = [
  { slug: "google/gemini-3-7-flash", label: "Gemini 3 7 flash" },
  { slug: "anthropic/claude-sonnet-5-5", label: "Claude sonnet 5 5" },
];

const PLAN = {
  plan_slug: "pro",
  status: "active",
  max_projects: 10,
  model_selection: true,
  custom_domain: false,
  export_enabled: true,
  history_enabled: true,
  priority_generation: true,
  allowed_model_tiers: null,
  frodi_balance: 0,
};

function plan(model_selection: boolean) {
  return { frodi: 1, rodi: 1, plan: "pro", entitlements: { ...PLAN, model_selection } };
}

beforeEach(() => {
  localStorage.clear();
  resetChatModels();
  apiMock.mockReset();
  tokenMock.mockReturnValue("tok");
  statusMock.mockReturnValue(null);
});

describe("the message's model", () => {
  it("is Auto (no field) until the user picks one", () => {
    expect(readStoredChatModel()).toBe("auto");
    expect(requestModel()).toBeUndefined();
    expect(modelField()).toEqual({});
  });

  it("is the stored pick, read at send time", () => {
    storeChatModel("anthropic/claude-sonnet-5-5");
    expect(localStorage.getItem(CHAT_MODEL_KEY)).toBe("anthropic/claude-sonnet-5-5");
    expect(requestModel()).toBe("anthropic/claude-sonnet-5-5");
    expect(modelField()).toEqual({ model: "anthropic/claude-sonnet-5-5" });
  });

  it("goes back to Auto when Auto is stored", () => {
    storeChatModel("auto");
    expect(modelField()).toEqual({});
  });
});

describe("useChatModel", () => {
  it("offers a BYOK account the models its key reaches, without a plan badge", async () => {
    apiMock.mockResolvedValue({ selectable: true, own_key: true, models: MODELS });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.pickable).toBe(true));
    expect(result.current.ownKey).toBe(true);
    expect(result.current.locked).toBe(false);
    expect(result.current.models.map((m) => m.slug)).toEqual(MODELS.map((m) => m.slug));
    expect(apiMock).toHaveBeenCalledWith("/auth/forge/models", { retries: 0 });
  });

  it("offers a plan with model choice its list, as a plan (not own key)", async () => {
    statusMock.mockReturnValue(plan(true));
    apiMock.mockResolvedValue({ selectable: true, own_key: false, models: MODELS });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.pickable).toBe(true));
    expect(result.current.ownKey).toBe(false);
  });

  it("never asks for a plan without model choice, and says it is locked", async () => {
    statusMock.mockReturnValue(plan(false));
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.locked).toBe(true);
    expect(result.current.pickable).toBe(false);
    expect(apiMock).not.toHaveBeenCalled();
  });

  it("does not ask when signed out", async () => {
    tokenMock.mockReturnValue(null);
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.pickable).toBe(false);
    expect(apiMock).not.toHaveBeenCalled();
  });

  it("keeps a stored pick that is still offered", async () => {
    storeChatModel("anthropic/claude-sonnet-5-5");
    apiMock.mockResolvedValue({ selectable: true, own_key: true, models: MODELS });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.pickable).toBe(true));
    expect(result.current.value).toBe("anthropic/claude-sonnet-5-5");
    expect(requestModel()).toBe("anthropic/claude-sonnet-5-5");
  });

  it("drops a stored pick the key can no longer reach, back to Auto (a provided credit ended)", async () => {
    storeChatModel("openai/gpt-6-luna");
    apiMock.mockResolvedValue({ selectable: true, own_key: true, models: MODELS });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.pickable).toBe(true));
    expect(result.current.value).toBe("auto");
    expect(requestModel()).toBeUndefined();
  });

  it("drops the pick when the API says this account can no longer choose", async () => {
    storeChatModel("anthropic/claude-sonnet-5-5");
    apiMock.mockResolvedValue({ selectable: false, own_key: false, models: [] });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.pickable).toBe(false);
    expect(requestModel()).toBeUndefined();
  });

  it("changes nothing when the list cannot be fetched", async () => {
    storeChatModel("anthropic/claude-sonnet-5-5");
    apiMock.mockRejectedValue(new Error("502"));
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.pickable).toBe(false);
    expect(result.current.value).toBe("anthropic/claude-sonnet-5-5");
    expect(requestModel()).toBe("anthropic/claude-sonnet-5-5");
  });

  it("stores and applies a new pick", async () => {
    apiMock.mockResolvedValue({ selectable: true, own_key: true, models: MODELS });
    const { result } = renderHook(() => useChatModel());
    await waitFor(() => expect(result.current.pickable).toBe(true));
    result.current.choose("google/gemini-3-7-flash");
    await waitFor(() => expect(result.current.value).toBe("google/gemini-3-7-flash"));
    expect(requestModel()).toBe("google/gemini-3-7-flash");
  });

  it("asks the API once for several components in the same page", async () => {
    apiMock.mockResolvedValue({ selectable: true, own_key: true, models: MODELS });
    const first = renderHook(() => useChatModel());
    const second = renderHook(() => useChatModel());
    await waitFor(() => expect(first.result.current.pickable).toBe(true));
    await waitFor(() => expect(second.result.current.pickable).toBe(true));
    expect(apiMock).toHaveBeenCalledTimes(1);
  });
});
