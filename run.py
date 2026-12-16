"""Local launcher:  python run.py   (development)   |   gunicorn 'run:app'   (server)"""
import os
from fantasyhub.app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("FH_HOST", "127.0.0.1"), port=int(os.environ.get("FH_PORT", "5000")), debug=False)
