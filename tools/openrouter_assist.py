#!/usr/bin/env python3
"""Single-shot OpenRouter call used to delegate small, well-scoped sub-tasks
(e.g. "summarize this one disassembly snippet") to a cheaper model, with
Claude staying the coordinator. No retry loop, no agent behavior here.

Key resolution order: tools/.openrouter_key (gitignored, one line) then the
OPENROUTER_API_KEY env var.
"""
import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

API_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "deepseek/deepseek-v4.1-flash-1017"
KEY_FILE = Path(__file__).parent / ".openrouter_key"
STATUSLINE_MARKER = Path.home() / ".cache/claude-statusline/openrouter_last_used"


def _mark_active() -> None:
    """Lets ~/.claude/statusline.sh show an 'openrouter: active' segment briefly."""
    try:
        STATUSLINE_MARKER.parent.mkdir(parents=True, exist_ok=True)
        STATUSLINE_MARKER.write_text(str(int(time.time())))
    except OSError:
        pass


def load_api_key() -> str:
    if KEY_FILE.exists():
        key = KEY_FILE.read_text().strip()
        if key:
            return key
    import os

    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    sys.exit(
        f"No API key found. Put it in {KEY_FILE} or set OPENROUTER_API_KEY."
    )


def ask(prompt: str, context: str | None = None, timeout: float = 60.0) -> str:
    api_key = load_api_key()
    _mark_active()
    messages = []
    if context:
        messages.append({"role": "system", "content": context})
    messages.append({"role": "user", "content": prompt})

    req = urllib.request.Request(
        API_URL,
        data=json.dumps({"model": MODEL, "messages": messages}).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        sys.exit(f"OpenRouter HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        sys.exit(f"OpenRouter request failed: {e}")

    try:
        return body["choices"][0]["message"]["content"]
    except (KeyError, IndexError):
        sys.exit(f"Unexpected OpenRouter response: {json.dumps(body)[:2000]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt", help="The question/task for the model")
    parser.add_argument(
        "--file",
        help="Optional file whose contents are passed as system context "
        "(e.g. an asm snippet)",
    )
    args = parser.parse_args()

    context = Path(args.file).read_text() if args.file else None
    print(ask(args.prompt, context))


if __name__ == "__main__":
    main()
