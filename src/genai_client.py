import os
import json
import re
from typing import Dict, List, Optional, Tuple

# Newest stable model in Google's fast tier first, then the ones it replaced.
# Google's names no longer carry a sortable version (Helium succeeded Hydrogen,
# which succeeded 3.8 Flash), and "-latest" aliases may serve previews, so the
# order is set here. The alias is only a last resort if every model is retired.
# Set GEMINI_MODEL in secrets or the environment to try another model first.
GEMINI_MODELS = ("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-flash-latest")


class ScreenshotReadError(Exception):
    """No Gemini model returned usable counts."""


def _setting(name: str) -> Optional[str]:
    try:
        import streamlit as st

        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return os.environ.get(name)


def _log(message: str) -> None:
    """Write to the app log, which only the app's owner can see."""
    print(f"Gemini: {message}", flush=True)


def model_order() -> List[str]:
    preferred = _setting("GEMINI_MODEL")
    return list(dict.fromkeys([*([preferred] if preferred else []), *GEMINI_MODELS]))


def _get_api_key(preferred_api_key: Optional[str] = None) -> Optional[str]:
    # Priority: explicit param > st.secrets > env var
    if preferred_api_key:
        return preferred_api_key
    try:
        import streamlit as st  # local import to avoid hard dependency if not used
        if hasattr(st, "secrets") and "GOOGLE_CLOUD_API_KEY" in st.secrets:
            return st.secrets["GOOGLE_CLOUD_API_KEY"]
    except Exception:
        pass
    return os.environ.get("GOOGLE_CLOUD_API_KEY")


def _parse_counts_from_json_like(
    obj_or_text, ingredient_names: List[str]
) -> Dict[str, int]:
    # Initialize all to 0
    counts: Dict[str, int] = {name: 0 for name in ingredient_names}

    # 1) If it's already a dict of numbers, coerce
    if isinstance(obj_or_text, dict):
        # Some APIs return {"response": "..."}; handle that below
        if all(
            k in ingredient_names and isinstance(v, (int, float, str))
            for k, v in obj_or_text.items()
        ):
            for k, v in obj_or_text.items():
                try:
                    counts[k] = int(v)
                except Exception:
                    counts[k] = 0
            return counts

        # Fallback if dict has "response" string
        if "response" in obj_or_text and isinstance(obj_or_text["response"], str):
            obj_or_text = obj_or_text["response"]
        else:
            # Unknown dict shape; return zeros
            return counts

    # 2) If it's a string like "Leaf: 12, Sand: 15, ..."
    if isinstance(obj_or_text, str):
        # Extract pairs "Name: number"
        # Match ingredient names with letters/spaces and integer counts
        pairs = re.findall(r"([A-Za-z ]+)\s*:\s*(-?\d+)", obj_or_text)
        for name, num_str in pairs:
            normalized = name.strip()
            if normalized in counts:
                try:
                    counts[normalized] = int(num_str)
                except Exception:
                    counts[normalized] = 0
        return counts

    # 3) Unknown type; return zeros
    return counts


def extract_counts_from_image(
    image_bytes: bytes,
    mime_type: Optional[str],
    ingredient_names: List[str],
    api_key: Optional[str] = None,
) -> Tuple[str, Dict[str, int]]:
    """
    Calls Google GenAI to extract ingredient counts from the provided image.
    Returns (model_used, counts_dict), or raises ScreenshotReadError.
    Secrets priority: provided api_key > st.secrets > env var
    """
    key = _get_api_key(api_key)
    if not key:
        raise ScreenshotReadError("Missing API key.")

    try:
        import httpx
        from google import genai
        from google.genai import errors, types
    except Exception as e:
        raise ScreenshotReadError(f"Could not import google-genai: {e}") from e

    os.environ["GOOGLE_CLOUD_API_KEY"] = key

    client = genai.Client(
        vertexai=True,
        api_key=os.environ.get("GOOGLE_CLOUD_API_KEY"),
    )

    msg_image = types.Part.from_bytes(
        data=image_bytes,
        mime_type=mime_type or "image/jpeg",
    )

    # ingredient_names is the live recipe sheet's header order, which changes with each event.
    ingredient_list = ", ".join(ingredient_names)
    example = json.dumps({name: 2 for name in ingredient_names})
    prompt_text = f"""You are given a screenshot of TT2 alchemy ingredients.
Reading left to right, top to bottom, the ingredients appear in this exact order:
{ingredient_list}

Return a JSON object with EXACTLY these keys and integer values only:
{ingredient_list}

Example format (keys only, no extra text):
{example}

If an ingredient is missing, set it to 0.
Output must be JSON only."""

    msg_text = types.Part.from_text(text=prompt_text)

    # Ask the model to produce an object with integer properties per ingredient
    schema_properties = {name: {"type": "INTEGER"} for name in ingredient_names}
    generate_content_config = types.GenerateContentConfig(
        max_output_tokens=8192,
        safety_settings=[
            types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="OFF"),
        ],
        response_mime_type="application/json",
        response_schema={
            "type": "OBJECT",
            "properties": schema_properties,
            "additionalProperties": False,
        },
        # "low" is accepted by every model in GEMINI_MODELS; "minimal" is not.
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    )

    contents = [
        types.Content(
            role="user",
            parts=[msg_image, msg_text],
        ),
    ]

    failures = []
    for model in model_order():
        try:
            full_text = "".join(
                chunk.text
                for chunk in client.models.generate_content_stream(
                    model=model, contents=contents, config=generate_content_config
                )
                if getattr(chunk, "text", None)
            )
        except errors.APIError as exc:
            _log(f"{model} failed: {exc.code} {exc.status}: {exc.message}")
            if exc.code == 401:
                raise ScreenshotReadError("Google rejected the API key.") from exc
            failures.append(f"{model}: {exc.code}")
            continue
        except httpx.HTTPError as exc:
            _log(f"{model} failed: {type(exc).__name__}: {exc}")
            raise ScreenshotReadError("Couldn't connect to Google.") from exc
        parsed = _load_json_object(full_text)
        if parsed and any(name in parsed for name in ingredient_names):
            known = {name: parsed[name] for name in ingredient_names if name in parsed}
            _log(f"screenshot read by {model}")
            return model, _parse_counts_from_json_like(known, ingredient_names)
        _log(f"{model} failed: no counts in its reply: {full_text[:200]!r}")
        failures.append(f"{model}: no counts returned")
    raise ScreenshotReadError("No Gemini model could read the screenshot (" + "; ".join(failures) + ").")


def _load_json_object(text: str) -> Optional[dict]:
    """The JSON object in text, even if the model wrapped it in other words."""
    match = re.search(r"\{[\s\S]*\}", text)
    try:
        parsed = json.loads(match.group(0)) if match else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
