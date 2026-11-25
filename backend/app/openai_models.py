"""Shared OpenAI model defaults and Chat Completions parameters."""

DEFAULT_TEXT_MODEL = "gpt-6-luna"


def completion_parameters(model: str, *, temperature: float, max_tokens: int | None = None) -> dict:
    """Use the GPT-6 token limit name while preserving older model overrides."""
    params = {"temperature": temperature}
    if model.startswith("gpt-6-"):
        params["reasoning_effort"] = "none"
        if max_tokens is not None:
            params["max_completion_tokens"] = max_tokens
    elif max_tokens is not None:
        params["max_tokens"] = max_tokens
    return params
