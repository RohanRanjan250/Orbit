import os
from flask import Flask
app = Flask(__name__)

@app.get("/")
def index():
    return "ok"

@app.get("/api/health")
def health():
    return {"ok": True}

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
