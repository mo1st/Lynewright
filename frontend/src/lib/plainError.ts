import { ApiError } from "../api/client";

/** The reason a request failed, in words that say what to do. */
export function plainError(error: unknown, fallback: string): string {
  if (error instanceof ApiError && error.status === 403) return "Only an administrator of this project can do that. Ask one, or let them give you the right.";
  if (error instanceof TypeError) return "The server cannot be reached. Check the connection and try again.";
  return error instanceof Error && error.message ? error.message : fallback;
}
export const isForbidden = (error: unknown) => error instanceof ApiError && error.status === 403;
/** Something changed in the meantime, or is needed first. What the page shows may be old. */
export const isConflict = (error: unknown) => error instanceof ApiError && error.status === 409;
/** The server is older than this page, or the function is switched off there. */
export const isMissing = (error: unknown) => error instanceof ApiError && error.status === 404;
