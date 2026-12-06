import { beforeEach, describe, expect, it, vi } from "vitest";

import { CHAT_MODEL_KEY } from "@/lib/chat-model";
import { apiChatClient } from "./chat-client";

vi.mock("@/lib/api", () => ({
  api: vi.fn(async () => [{ id: "chat-1" }]),
  apiBase: () => "http://api",
  getToken: () => "tok",
  logoutToHome: vi.fn(),
  readApiError: vi.fn(),
}));
vi.mock("@/lib/sse", () => ({ readSseStream: vi.fn(async () => undefined) }));

let sent: Record<string, unknown>[] = [];

beforeEach(() => {
  localStorage.clear();
  sent = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init: RequestInit) => {
      sent.push(JSON.parse(String(init.body)));
      return { ok: true, body: {} };
    }),
  );
});

describe("the project chat client", () => {
  it("sends the chosen model with every message (slides, codelab)", async () => {
    localStorage.setItem(CHAT_MODEL_KEY, "anthropic/claude-sonnet-5-5");
    const client = apiChatClient("p1");
    await client.send({ content: "Add a slide", mode: "agent" }, () => undefined, new AbortController().signal);
    await client.send(
      { content: "Shorten", mode: "agent", target: { slideId: "s1" }, action: "shorten" },
      () => undefined,
      new AbortController().signal,
    );
    expect(sent.map((body) => body.model)).toEqual(["anthropic/claude-sonnet-5-5", "anthropic/claude-sonnet-5-5"]);
    expect(sent[1]).toMatchObject({ target: { slideId: "s1" }, action: "shorten" });
  });

  it("sends no model on Auto", async () => {
    const client = apiChatClient("p1");
    await client.send({ content: "Add a slide", mode: "agent" }, () => undefined, new AbortController().signal);
    expect(sent[0]).toEqual({ content: "Add a slide", mode: "agent" });
  });

  it("keeps a model set on the message itself", async () => {
    localStorage.setItem(CHAT_MODEL_KEY, "anthropic/claude-sonnet-5-5");
    const client = apiChatClient("p1");
    await client.send(
      { content: "Add a slide", mode: "agent", model: "google/gemini-3-7-flash" },
      () => undefined,
      new AbortController().signal,
    );
    expect(sent[0].model).toBe("google/gemini-3-7-flash");
  });
});
