import os
from flask import Flask

redis_url = os.getenv("REDIS_URL")
host, port = redis_url.removeprefix("redis://").split(":")   # crashes with AttributeError when unset
app = Flask(__name__)

@app.get("/")
def index():
    return "ok"

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
