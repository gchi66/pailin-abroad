from openai import OpenAI
import os
from app.openai_models import DEFAULT_TEXT_MODEL, completion_parameters

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

resp = client.chat.completions.create(
    model=DEFAULT_TEXT_MODEL,
    **completion_parameters(DEFAULT_TEXT_MODEL, temperature=0),
    messages=[{"role": "user", "content": "Say hello"}]
)

print(resp.choices[0].message.content)
