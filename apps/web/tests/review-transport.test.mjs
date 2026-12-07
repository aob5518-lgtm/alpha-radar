import assert from "node:assert/strict";
import test from "node:test";
import {
  publicAddress,
  reviewBaseUrl,
} from "../src/lib/ai/review-transport.ts";

test("model endpoints must use public HTTPS without credentials or embedded parameters", () => {
  assert.equal(
    reviewBaseUrl("https://api.example.com/v1/"),
    "https://api.example.com/v1",
  );
  for (const base of [
    "http://api.example.com/v1",
    "https://169.254.169.254/v1",
    "https://name:password@api.example.com/v1",
    "https://api.example.com/v1?key=unused",
    "https://api.example.com:444/v1",
  ])
    assert.throws(() => reviewBaseUrl(base));
  for (const address of [
    "127.0.0.1",
    "172.18.0.1",
    "169.254.169.254",
    "192.168.0.1",
    "::1",
  ])
    assert.equal(publicAddress(address), false);
  assert.equal(publicAddress("8.8.8.8"), true);
});
