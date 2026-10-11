import json
import os
from flask import Flask

with open("settings.json") as f:
    SETTINGS = json.load(f)

app = Flask(__name__)

@app.get("/")
def index():
    return SETTINGS["greeting"]

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
