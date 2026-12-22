from __future__ import annotations

import json
import logging

from flask import Flask, Response
from waitress import serve

from app.navproxy.rms.logging_config import configure_logging
from app.navproxy.rms.subscriber import subscribe


server_logger = logging.getLogger(
  "app.navproxy.rms.server"
)

app = Flask(__name__)

configure_logging()

app.logger.handlers.clear()

for handler in server_logger.handlers:
  app.logger.addHandler(handler)

app.logger.setLevel(logging.INFO)
app.logger.propagate = False

waitress_logger = logging.getLogger("waitress")
waitress_logger.handlers.clear()
for handler in server_logger.handlers:
  waitress_logger.addHandler(handler)
waitress_logger.setLevel(logging.INFO)
waitress_logger.propagate = False


@app.get("/api/rms/aviators/<aviator_id>/stream")
def stream_aviator(aviator_id: str):
  return stream_messages(aviator_id)


@app.get("/api/rms/installation/stream")
def stream_installation():
  return stream_messages(None)


def stream_messages(aviator_id: str | None):

  def generate():
    messages = subscribe(aviator_id)

    try:
      for message in messages:
        if message is None:
          yield ": keepalive\n\n"
        else:
          yield f"data: {json.dumps(message)}\n\n"

    except Exception:
      server_logger.exception(
        "RMS streaming failed: aviator_id=%s",
        aviator_id,
      )

    finally:
      messages.close()

  return Response(
    generate(),
    mimetype="text/event-stream",
    headers={
      "Cache-Control": "no-cache",
      "X-Accel-Buffering": "no",
    },
  )


def main():

  server_logger.info(
    "RMS production WSGI server starting on 127.0.0.1:5051"
  )
  serve(
    app,
    host="127.0.0.1",
    port=5051,
    threads=2,
  )



if __name__ == "__main__":
  main()

