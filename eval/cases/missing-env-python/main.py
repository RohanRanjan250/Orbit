import os
from flask import Flask

STRIPE_KEY = os.environ["STRIPE_SECRET_KEY"]
app = Flask(__name__)

@app.get("/")
def index():
    return "ok"

app.run(host="0.0.0.0", port=int(os.environ["PORT"]))
