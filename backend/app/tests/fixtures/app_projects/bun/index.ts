import { Hono } from "hono";

const app = new Hono();
app.get("/", (context) => context.json({ text: "hello from bun" }));

export default { port: Number(process.env.PORT ?? 3000), hostname: "0.0.0.0", fetch: app.fetch };
