// Keep the old cookie path so already authorized browsers retain access.
export const alertWebApi = "/api/event-semi-auto";
export const paperOperatorApi = alertWebApi + "/simulator";
const sessionPath = alertWebApi + "/session";

export async function operatorSession(
  method: "GET" | "POST" | "DELETE",
  code?: string,
  signal?: AbortSignal,
) {
  const headers = new Headers();
  if (method === "POST") {
    headers.set("content-type", "application/json");
  }
  const response = await fetch(sessionPath, {
    method,
    headers,
    body: method === "POST" ? JSON.stringify({ code }) : undefined,
    signal,
    cache: "no-store",
  });
  if (response.status === 204) return true;
  if (response.status === 401) return false;
  throw new Error("alerts_unavailable");
}
