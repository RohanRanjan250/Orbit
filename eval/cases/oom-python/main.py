import os
from flask import Flask
print("warming embeddings cache")
EMBEDDINGS = [bytearray(32 * 1024 * 1024) for _ in range(20)]
app = Flask(__name__)

@app.get("/")
def index():
    return "ok"

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
