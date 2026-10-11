import os
import requests  # not in requirements.txt
from flask import Flask
app = Flask(__name__)

@app.get("/")
def index():
    return requests.__version__

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
