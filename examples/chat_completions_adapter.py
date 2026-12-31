"""Reference adapter for a non-streaming Chat Completions endpoint."""

import json
import os
import sys
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    """Keep model inputs and credentials on the configured endpoint."""

    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


def completion_request(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object on stdin.")
    model, messages, parameters = data.get("model"), data.get("messages"), data.get("parameters")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string.")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty array.")
    if not isinstance(parameters, dict):
        raise ValueError("parameters must be an object.")
    reserved = {"model", "messages", "stream", "stream_options", "n", "response_format"}
    if reserved.intersection(parameters):
        raise ValueError("parameters contains a field controlled by this adapter.")

    payload = dict(parameters)
    mode = payload.pop("output_mode", "prompt")
    payload.update(model=model, messages=messages, stream=False)
    if mode == "json_object":
        payload["response_format"] = {"type": "json_object"}
    elif mode == "json_schema":
        schema = data.get("response_schema")
        if not isinstance(schema, dict):
            raise ValueError("json_schema mode requires response_schema to be an object.")
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "evaluation_result", "strict": True, "schema": schema},
        }
    elif mode != "prompt":
        raise ValueError("output_mode must be prompt, json_object, or json_schema.")
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError):
        raise ValueError("The adapter input must contain valid UTF-8 JSON.") from None


def model_text(response):
    try:
        choice, = response["choices"]
        message = choice["message"]
        if choice.get("finish_reason") not in (None, "stop") or message.get("refusal"):
            raise ValueError
        content = message["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError
        return content.encode("utf-8")
    except (AttributeError, KeyError, TypeError, UnicodeError, ValueError):
        raise ValueError("Expected one complete, non-empty text completion.") from None


def fail(code, message):
    print(f"Chat Completions adapter: {message}", file=sys.stderr)
    return code


def main():
    endpoint = os.environ.get("PROMPT_MODEL_CHAT_URL", "").strip()
    try:
        url = urlsplit(endpoint)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.fragment:
            raise ValueError
    except ValueError:
        return fail(2, "Set PROMPT_MODEL_CHAT_URL to an HTTP(S) Chat Completions endpoint.")

    try:
        data = json.load(sys.stdin.buffer)
    except (UnicodeError, ValueError):
        return fail(2, "Expected valid UTF-8 JSON on stdin.")
    try:
        body = completion_request(data)
    except ValueError as error:
        return fail(2, str(error))

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    key = os.environ.get("PROMPT_MODEL_API_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=60) as response:
            model_output = model_text(json.load(response))
    except HTTPError as error:
        return fail(4, f"The endpoint returned HTTP {error.code}.")
    except (OSError, HTTPException):
        return fail(3, "Could not complete the HTTP request. Check the endpoint and network.")
    except (UnicodeError, ValueError):
        return fail(5, "The endpoint did not return one complete text completion.")

    sys.stdout.buffer.write(model_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
