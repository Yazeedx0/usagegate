import os

import usagegate  # +
from anthropic import Anthropic

client = Anthropic()
ug = usagegate.Client(  # +
    server_url="http://127.0.0.1:8491",  # +
    api_key=os.environ["USAGEGATE_API_KEY"],  # +
    spool_dir="./spool",  # +
)  # +

reply = ug.anthropic.messages(  # +
    client,  # +
    tags={"project": "ai-tutor"},  # +
    model="claude-haiku-4-5",
    max_tokens=256,
    messages=[{"role": "user", "content": "Explain compound interest."}],
)
print(reply.content)
