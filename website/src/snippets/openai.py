import os

import usagegate  # +
from openai import OpenAI

client = OpenAI()
ug = usagegate.Client(  # +
    server_url="http://127.0.0.1:8491",  # +
    api_key=os.environ["USAGEGATE_API_KEY"],  # +
    spool_dir="./spool",  # +
)  # +

reply = ug.openai.chat(  # +
    client,  # +
    tags={"project": "ai-tutor"},  # +
    model="gpt-4o-mini",
    max_tokens=256,
    messages=[{"role": "user", "content": "Explain compound interest."}],
)
print(reply.choices[0].message.content)
