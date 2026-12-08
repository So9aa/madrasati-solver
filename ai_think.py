# if my key expired get urs here : https://enter.pollinations.ai/keys

import os
import sys

from openai import OpenAI

client = OpenAI(
    base_url="https://gen.pollinations.ai/v1",
    
    api_key=os.environ.get("POLLINATIONS_API_KEY", "sk_0RMARCcgN0BlN9nCX45ggNEAYbj74v0K"), # my key please dont do anything bad <3 
)

MODEL = "openai/gpt-5.4-nano"


def think(prompt: str, system: str | None = None) -> str:
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    r = client.chat.completions.create(model=MODEL, messages=messages)
    return r.choices[0].message.content.strip()


if __name__ == "__main__":
    print(think(" ".join(sys.argv[1:]) or "Write a haiku about coding."))
