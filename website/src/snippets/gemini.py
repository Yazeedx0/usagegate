import os

import usagegate  # +
from google import genai

client = genai.Client()
ug = usagegate.Client(  # +
    server_url="http://127.0.0.1:8491",  # +
    api_key=os.environ["USAGEGATE_API_KEY"],  # +
    spool_dir="./spool",  # +
)  # +

reply = ug.gemini.generate_content(  # +
    client,  # +
    tags={"project": "ai-tutor"},  # +
    model="gemini-2.5-flash",
    contents="Explain compound interest.",
    config={"max_output_tokens": 256},
)
print(reply.text)
