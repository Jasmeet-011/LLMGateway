"""The metrics settings `.env.example` documents are the ones the code defaults to (M19, D-126).

The file's lines for them are commented out, so the documented value is what an unset variable
means: 127.0.0.1 and 9100. A test reads those two lines and compares them with the settings
functions called on an empty environment, and with the literals D-126 gives, so a default changed
in only one of the two places fails here.
"""

import re
from pathlib import Path

from llmgateway.config import metrics_addr, metrics_port

ENV_EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"


def documented(name: str) -> str:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    found = re.findall(rf"^#?\s*{name}=(\S*)\s*$", text, re.MULTILINE)
    assert len(found) == 1, (name, found)
    return str(found[0])


def test_env_example_documents_the_default_metrics_port() -> None:
    assert documented("LLMGATEWAY_METRICS_PORT") == "9100"
    assert documented("LLMGATEWAY_METRICS_PORT") == str(metrics_port({}))


def test_env_example_documents_the_default_metrics_address() -> None:
    assert documented("LLMGATEWAY_METRICS_ADDR") == "127.0.0.1"
    assert documented("LLMGATEWAY_METRICS_ADDR") == metrics_addr({})
