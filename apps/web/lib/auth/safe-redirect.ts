const FALLBACK_PATH = "/dashboard";

/** Accepts only a same-site relative path. Anything else becomes /dashboard. */
export function safeRedirectPath(input: string | null | undefined): string {
  if (typeof input !== "string") {
    return FALLBACK_PATH;
  }

  const value = input.trim();
  if (!isRelativePath(value)) {
    return FALLBACK_PATH;
  }

  let decoded = value;
  try {
    decoded = decodeURIComponent(value);
  } catch {
    return FALLBACK_PATH;
  }

  if (!isRelativePath(decoded)) {
    return FALLBACK_PATH;
  }

  return value;
}

function isRelativePath(value: string): boolean {
  return (
    value.length > 0 &&
    value.startsWith("/") &&
    !value.startsWith("//") &&
    !value.includes("\\") &&
    !value.includes("://")
  );
}
