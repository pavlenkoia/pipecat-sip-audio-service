"""Serve the trusted local Silero v5_6_ru model over a loopback-only HTTP port."""

import argparse
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer

import torch

_RATE = 8000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("weights", help="Path to the trusted v5_6_ru.pt package")
    parser.add_argument("--speaker", default="baya", choices=("xenia", "kseniya", "baya", "eugene", "aidar"))
    parser.add_argument("--port", type=int, default=18739)
    args = parser.parse_args()
    torch.set_num_threads(4)
    model = torch.package.PackageImporter(args.weights).load_pickle("tts_models", "model")
    model.to(torch.device("cpu"))

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(5)
            super().setup()

        def do_POST(self) -> None:
            if self.path != "/synthesize":
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError
                body = self.rfile.read(size)
                text = body.decode("utf-8")
                if len(body) != size or not text.strip():
                    raise ValueError
            except ValueError:
                self.send_error(400)
                return
            try:
                with torch.inference_mode():
                    audio = model.apply_tts(text=text, speaker=args.speaker, sample_rate=_RATE)
                    if not 0 < audio.numel() <= _RATE * 30:
                        raise ValueError("invalid audio duration")
                    pcm = (audio * 32768).round().clamp(-32768, 32767).short().numpy().astype("<i2", copy=False)
            except Exception:
                logging.error("Silero synthesis failed")
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(pcm.nbytes))
            self.end_headers()
            self.wfile.write(pcm)

    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
