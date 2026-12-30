from fastapi import FastAPI

app = FastAPI(title="Greeting")


@app.get("/")
def greeting() -> dict[str, str]:
    return {"text": "hello from python"}


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}
