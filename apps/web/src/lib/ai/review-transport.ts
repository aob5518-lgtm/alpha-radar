import { lookup } from "node:dns/promises";
import { request } from "node:https";
import { BlockList, isIP } from "node:net";

const blocked = new BlockList();
for (const [address, prefix] of [
  ["0.0.0.0", 8],
  ["10.0.0.0", 8],
  ["100.64.0.0", 10],
  ["127.0.0.0", 8],
  ["169.254.0.0", 16],
  ["172.16.0.0", 12],
  ["192.0.0.0", 24],
  ["192.0.2.0", 24],
  ["192.88.99.0", 24],
  ["192.168.0.0", 16],
  ["198.18.0.0", 15],
  ["198.51.100.0", 24],
  ["203.0.113.0", 24],
  ["224.0.0.0", 4],
  ["240.0.0.0", 4],
] as const)
  blocked.addSubnet(address, prefix);

export function reviewBaseUrl(raw: string): string {
  const url = new URL(raw.trim());
  if (
    url.protocol !== "https:" ||
    url.port ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    url.hostname.length > 253 ||
    !url.hostname.includes(".") ||
    isIP(url.hostname) ||
    !/^[a-z0-9.-]+$/i.test(url.hostname) ||
    /%(?:0a|0d|2f|5c)/i.test(url.pathname)
  )
    throw new Error("invalid_provider_url");
  return url.origin + url.pathname.replace(/\/+$/, "");
}

export function publicAddress(address: string): boolean {
  return isIP(address) === 4 && !blocked.check(address);
}

export async function reviewTransport(
  base: string,
  apiKey: string,
  data: object,
): Promise<unknown> {
  const url = new URL(reviewBaseUrl(base) + "/chat/completions");
  const signal = AbortSignal.timeout(25_000);
  const addresses = await lookup(url.hostname, { all: true, family: 4 });
  const first = addresses[0];
  if (!first || addresses.some(({ address }) => !publicAddress(address)))
    throw new Error("invalid_provider_address");
  signal.throwIfAborted();
  const body = JSON.stringify(data);
  return new Promise((resolve, reject) => {
    // Connect to the validated address and authenticate TLS against the original DNS name.
    const outgoing = request(
      {
        hostname: first.address,
        servername: url.hostname,
        port: 443,
        path: url.pathname,
        method: "POST",
        agent: false,
        signal,
        headers: {
          Host: url.hostname,
          Authorization: "Bearer " + apiKey,
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
        },
      },
      (incoming) => {
        if (incoming.statusCode !== 200) {
          incoming.destroy();
          reject(new Error("provider_http_error"));
          return;
        }
        const chunks: Buffer[] = [];
        let size = 0;
        incoming.on("data", (chunk: Buffer) => {
          size += chunk.length;
          if (size > 128 * 1024) {
            incoming.destroy(new Error("provider_response_too_large"));
            return;
          }
          chunks.push(chunk);
        });
        incoming.on("error", reject);
        incoming.on("end", () => {
          try {
            resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
          } catch {
            reject(new Error("invalid_provider_response"));
          }
        });
      },
    );
    outgoing.on("error", reject);
    outgoing.end(body);
  });
}
