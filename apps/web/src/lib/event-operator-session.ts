const sessionPath = "/api/v1/event-semi-auto/session";

export async function operatorSession(
  method: "GET" | "POST" | "DELETE",
  token?: string,
  signal?: AbortSignal,
) {
  const headers = new Headers();
  if (token) {
    headers.set("authorization", `Bearer ${token}`);
    headers.set("content-type", "application/json");
  }
  const response = await fetch(sessionPath, {
    method,
    headers,
    body: method === "POST" ? "{}" : undefined,
    signal,
    cache: "no-store",
  });
  if (response.status === 204) return true;
  if (response.status === 401) return false;
  throw new Error("semi_auto_unavailable");
}
