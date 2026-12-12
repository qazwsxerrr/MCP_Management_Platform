export class ApiError extends Error {
  status: number;
  errorType: string;
  detail: unknown;

  constructor(status: number, errorType: string, message: string, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.errorType = errorType;
    this.detail = detail;
  }
}

export async function apiRequest<T>(
  path: string,
  options?: RequestInit & { query?: Record<string, string | number | boolean | null | undefined> },
): Promise<T> {
  const { query, headers, ...rest } = options ?? {};
  let url = path;
  if (query) {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && v !== "") {
        params.set(k, String(v));
      }
    }
    const qs = params.toString();
    if (qs) {
      url += (url.includes("?") ? "&" : "?") + qs;
    }
  }

  const res = await fetch(url, {
    ...rest,
    headers: {
      "Content-Type": "application/json",
      ...headers,
    },
  });

  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }

  if (!res.ok) {
    if (parsed && typeof parsed === "object") {
      const obj = parsed as Record<string, unknown>;
      const errorType =
        typeof obj.error_type === "string"
          ? obj.error_type
          : res.status === 422
            ? "ValidationError"
            : `HTTP_${res.status}`;
      let message =
        typeof obj.message === "string"
          ? obj.message
          : typeof obj.detail === "string"
            ? obj.detail
            : "";
      if (!message && Array.isArray(obj.detail)) {
        message = obj.detail
          .map((item: unknown) => {
            if (item && typeof item === "object") {
              const d = item as Record<string, unknown>;
              const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
              return `${loc ? `${loc}: ` : ""}${String(d.msg ?? "")}`;
            }
            return String(item);
          })
          .join("; ");
      }
      throw new ApiError(res.status, errorType, message || `请求失败 (HTTP ${res.status})`, obj.detail);
    }
    throw new ApiError(
      res.status,
      `HTTP_${res.status}`,
      typeof parsed === "string" && parsed ? parsed : `请求失败 (HTTP ${res.status})`,
    );
  }

  return parsed as T;
}

export function formatApiError(err: unknown): string {
  if (err instanceof ApiError) {
    return `[${err.errorType}] ${err.message}`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return String(err);
}
