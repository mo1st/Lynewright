import { toTitleCase } from "@std/text/unstable-to-title-case";

Deno.serve({ port: Number(Deno.env.get("PORT") ?? 8000), hostname: "0.0.0.0" }, () =>
  Response.json({ text: "hello from deno", title: toTitleCase("a small test") }));
