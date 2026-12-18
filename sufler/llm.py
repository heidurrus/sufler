"""Tiny Ollama client (stdlib only). Everything degrades gracefully when Ollama is not running."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class Ollama:
    def __init__(self, url: str, model: str, timeout: float = 20.0):
        self.url, self.model, self.timeout = url.rstrip("/"), model, timeout
        self._think_param = True          # send think=false until the server objects
        self.ok = False
        self.reason = ""

    def _post(self, path: str, payload: dict, timeout: float | None = None) -> dict:
        req = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            return json.loads(r.read())

    def check(self) -> bool:
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=3) as r:
                tags = [m.get("name", "") for m in json.loads(r.read()).get("models", [])]
        except Exception as e:
            self.ok, self.reason = False, f"Ollama is not reachable at {self.url} ({e.__class__.__name__})"
            return False
        want = self.model if ":" in self.model else self.model + ":latest"
        if want not in tags and self.model not in tags:
            self.ok, self.reason = False, f"model '{self.model}' is not pulled (run: ollama pull {self.model})"
            return False
        self.ok, self.reason = True, ""
        return True

    def chat_json(self, system: str, user: str, schema: dict | str, max_tokens: int = 600,
                  temperature: float = 0.0, timeout: float | None = None) -> dict | None:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "format": schema,
            "keep_alive": "60m",
            "options": {"temperature": temperature, "num_ctx": 8192, "num_predict": max_tokens},
        }
        if self._think_param:
            payload["think"] = False
        try:
            data = self._post("/api/chat", payload, timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if self._think_param and e.code == 400:
                self._think_param = False            # model without a thinking mode
                return self.chat_json(system, user, schema, max_tokens, temperature, timeout)
            self.reason = f"Ollama error {e.code}: {body[:200]}"
            return None
        except Exception as e:
            self.reason = f"Ollama call failed: {e}"
            return None
        self.reason = ""
        text = data.get("message", {}).get("content", "")
        try:
            return json.loads(text)
        except Exception:
            pass
        a, b = text.find("{"), text.rfind("}")          # tolerate prose or code fences around the object
        if a != -1 and b > a:
            try:
                return json.loads(text[a:b + 1])
            except Exception:
                pass
        return None
