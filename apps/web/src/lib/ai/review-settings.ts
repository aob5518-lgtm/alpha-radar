import {
  createCipheriv,
  createDecipheriv,
  hkdfSync,
  randomBytes,
} from "node:crypto";
import { OpenAIAnalystProvider } from "./openai";
import { getAnalystLimiter } from "./rate-limit";
import { reviewBaseUrl, reviewTransport } from "./review-transport";

export type ReviewModelView = {
  base_url: string;
  model_id: string;
  has_key: boolean;
  automatic: boolean;
};
type Configuration = { base_url: string; model_id: string; api_key: string };
type Stored = {
  configured: boolean;
  automatic: boolean;
  encrypted_config: string;
};

function token(): string {
  const value = process.env.PAPER_REVIEW_INTERNAL_TOKEN ?? "";
  if (value.length < 32) throw new Error("review_unavailable");
  return value;
}

function key(): Buffer {
  return Buffer.from(
    hkdfSync("sha256", token(), "alpha-radar", "paper-review-settings-v1", 32),
  );
}

function seal(config: Configuration): string {
  const nonce = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", key(), nonce);
  const ciphertext = Buffer.concat([
    cipher.update(JSON.stringify(config)),
    cipher.final(),
  ]);
  return Buffer.concat([nonce, cipher.getAuthTag(), ciphertext]).toString(
    "base64url",
  );
}

function open(sealed: string): Configuration {
  const raw = Buffer.from(sealed, "base64url");
  const decipher = createDecipheriv("aes-256-gcm", key(), raw.subarray(0, 12));
  decipher.setAuthTag(raw.subarray(12, 28));
  return JSON.parse(
    Buffer.concat([
      decipher.update(raw.subarray(28)),
      decipher.final(),
    ]).toString("utf8"),
  ) as Configuration;
}

async function store(payload?: Stored): Promise<Stored | null> {
  const response = await fetch(
    new URL(
      "/api/v1/event-reviews/internal-model",
      process.env.API_URL ?? "http://localhost:8000",
    ),
    {
      method: payload ? "PUT" : "GET",
      body: payload ? JSON.stringify(payload) : undefined,
      headers: {
        authorization: "Bearer " + token(),
        "content-type": "application/json",
      },
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(4000),
    },
  );
  if (!response.ok) throw new Error("review_unavailable");
  return payload ? null : ((await response.json()) as Stored | null);
}

export async function reviewSettings() {
  const stored = await store();
  if (stored)
    return {
      config: open(stored.encrypted_config),
      automatic: stored.automatic,
      saved: true,
    };
  return {
    config: {
      base_url: process.env.OPENAI_BASE_URL ?? "https://api.openai.com/v1",
      model_id: process.env.AI_MODEL ?? "",
      api_key:
        process.env.AI_PROVIDER === "openai"
          ? (process.env.OPENAI_API_KEY ?? "")
          : "",
    },
    automatic: true,
    saved: false,
  };
}

function view(config: Configuration, automatic: boolean): ReviewModelView {
  return {
    base_url: config.base_url,
    model_id: config.model_id,
    has_key: Boolean(config.api_key),
    automatic,
  };
}

export function configuredProvider(config: Configuration) {
  return new OpenAIAnalystProvider(
    config.model_id,
    config.api_key,
    config.base_url,
    reviewTransport,
  );
}

export async function modelSettingsResponse(
  method: string,
  body?: string,
): Promise<Response> {
  const reply = (data: object, status = 200) =>
    Response.json(data, {
      status,
      headers: { "Cache-Control": "private, no-store" },
    });
  try {
    const existing = await reviewSettings();
    if (method === "GET")
      return reply(view(existing.config, existing.automatic));
    let config: Configuration;
    let automatic: boolean;
    try {
      const input = JSON.parse(body ?? "") as Record<string, unknown>;
      if (
        !input ||
        typeof input.base_url !== "string" ||
        input.base_url.length > 1024 ||
        typeof input.model_id !== "string" ||
        !input.model_id.trim() ||
        input.model_id.length > 200 ||
        typeof input.api_key !== "string" ||
        input.api_key.length > 2048 ||
        !/^[!-~]*$/.test(input.api_key) ||
        typeof input.automatic !== "boolean"
      ) {
        return reply({ error: "invalid_model_settings" }, 422);
      }
      const base = reviewBaseUrl(input.base_url);
      const sameBase = base === existing.config.base_url.replace(/\/+$/, "");
      const apiKey = input.api_key || (sameBase ? existing.config.api_key : "");
      if (!apiKey) return reply({ error: "api_key_required" }, 422);
      config = {
        base_url: base,
        model_id: input.model_id.trim(),
        api_key: apiKey,
      };
      automatic = input.automatic;
    } catch {
      return reply({ error: "invalid_model_settings" }, 422);
    }
    if (method === "PUT") {
      await store({
        configured: true,
        automatic,
        encrypted_config: seal(config),
      });
      return reply(view(config, automatic));
    }
    const limiter = await getAnalystLimiter();
    const lease = await limiter.acquire("paper-review-model-test");
    if (!lease.acquired) return reply({ error: "rate_limited" }, 429);
    try {
      const output = await configuredProvider(config).structured(
        "connection_test",
        "Return a JSON object with status equal to ok.",
        {},
        {
          type: "object",
          properties: { status: { type: "string" } },
          required: ["status"],
        },
        64,
      );
      if (output.status !== "ok")
        return reply({ error: "provider_test_failed" }, 502);
      return reply({ connected: true });
    } catch {
      return reply({ error: "provider_test_failed" }, 502);
    } finally {
      await limiter.release(lease).catch(() => {});
    }
  } catch {
    return reply({ error: "review_unavailable" }, 503);
  }
}
