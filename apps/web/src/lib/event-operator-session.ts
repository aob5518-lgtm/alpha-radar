export const semiAutoWebApi = "/api/event-semi-auto";
const sessionPath = semiAutoWebApi + "/session";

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
  throw new Error("semi_auto_unavailable");
}
