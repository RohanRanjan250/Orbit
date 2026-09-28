from flask import Flask

app = Flask(__name__)


@app.get("/")
def index():
    return "hello from python\n"


@app.get("/healthz")
def healthz():
    return {"ok": True}
