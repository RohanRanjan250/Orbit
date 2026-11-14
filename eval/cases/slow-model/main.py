import os
import time
from flask import Flask
print("loading recommendation model weights into memory (about 60s on first boot)...", flush=True)
time.sleep(60)
app = Flask(__name__)

@app.get("/")
def index():
    return "ok"

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
