"""Controlled loopback process for the Python and Windows workbench tests."""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


root = Path(__file__).parent


def loader(**choices):
    return {"input": {"required": {key: [values] for key, values in choices.items()}}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/system_stats":
            value = {"system": {"os": sys.platform, "argv": sys.argv, "comfyui_version": "controlled"}}
        elif self.path == "/object_info":
            value = {
                "UNETLoader": loader(unet_name=["test.safetensors"]),
                "CLIPLoader": loader(clip_name=["text.safetensors"]),
                "VAELoader": loader(vae_name=["vae.safetensors"]),
                "KSampler": loader(sampler_name=["euler"], scheduler=["normal"]),
                "KSamplerAdvanced": {}, "VAEDecodeTiled": {}, "EmptyLatentImage": {},
            } if "--models" in sys.argv else {}
        elif self.path == "/prompt":
            (root / "sent").write_text("received")
            value = {"prompt_id": "test"}
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(value).encode())

    do_POST = do_GET


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[-1])), Handler)
    (root / "port").write_text(str(server.server_port))
    server.serve_forever()
