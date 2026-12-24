"""Speech-to-text for guest voice messages (OpenAI transcription API, plain HTTP)."""
from pathlib import Path

import httpx

OPENAI_URL = "https://api.openai.com/v1/audio/transcriptions"


class OpenAITranscriber:
    def __init__(self, api_key: str, model: str, prompt: str = "", timeout: float = 60.0):
        self.api_key = api_key
        self.model = model
        self.prompt = prompt
        self.timeout = timeout

    def transcribe(self, path: str, media_type: str | None) -> str:
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        p = Path(path)
        with p.open("rb") as f:
            r = httpx.post(
                OPENAI_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                data={"model": self.model, "prompt": self.prompt} if self.prompt else {"model": self.model},
                files={"file": (p.name, f, media_type or "application/octet-stream")},
                timeout=self.timeout,
            )
        r.raise_for_status()
        text = (r.json().get("text") or "").strip()
        if not text:
            raise RuntimeError("empty transcript")
        return text
