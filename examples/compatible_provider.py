import openai

import usagegate


def main(ug: usagegate.Client, groq: openai.OpenAI, local: openai.OpenAI) -> tuple[str, str]:
    """OpenAI-compatible platforms reuse the OpenAI SDK: pick the registry entry by id.

    ``groq`` has builtin (upstream_unverified) prices; a self-hosted vLLM server has none, so
    the call passes an explicit bound (or configure an organization price catalog).
    """
    hosted = ug.provider("groq").chat(
        groq,
        model="llama-3.3-70b-versatile",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=16,
    )
    bound = usagegate.Bound.manual(
        nano=2_000_000, provider="vllm", api="chat.completions", model="my-llama"
    )  # $0.002 per attempt, set by the operator for their own hardware
    own = ug.provider("vllm").chat(
        local,
        bound=bound,
        model="my-llama",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=16,
    )
    return hosted.choices[0].message.content or "", own.choices[0].message.content or ""


if __name__ == "__main__":
    import os

    from _env import client

    with client() as ug:
        print(
            main(
                ug,
                openai.OpenAI(
                    base_url="https://api.groq.com/openai/v1", api_key=os.environ["GROQ_API_KEY"]
                ),
                openai.OpenAI(base_url="http://localhost:8000/v1", api_key="unused"),
            )
        )
