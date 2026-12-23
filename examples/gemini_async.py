import asyncio

from google import genai

import usagegate


async def main(ug: usagegate.AsyncClient, client: genai.Client) -> str:
    """Async guarded Gemini call. google-genai retries only with HttpRetryOptions (X7);
    UsageGate reproduces the client's policy and makes every retry its own attempt."""
    reply = await ug.gemini.generate_content(
        client,
        tags={"team": "research"},
        model="gemini-2.5-flash",
        contents="Name one prime number.",
        config={"max_output_tokens": 32, "thinking_config": {"thinking_budget": 0}},
    )
    return reply.text or ""


if __name__ == "__main__":
    from _env import async_client

    async def run() -> None:
        async with async_client() as ug:
            print(await main(ug, genai.Client()))

    asyncio.run(run())
