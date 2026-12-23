import openai

import usagegate


def main(ug: usagegate.Client, client: openai.OpenAI) -> str:
    """A guarded chat completion: admitted against the budget before it is sent."""
    try:
        reply = ug.openai.chat(
            client,
            tags={"team": "search", "user": "u-42"},  # selects the budget nodes
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "Say hello in one word."}],
            max_tokens=16,  # bounds the cost: unbounded requests are refused
        )
    except usagegate.BudgetExceeded as denied:
        return f"denied by node {denied.node}: {denied.reason}"
    return reply.choices[0].message.content or ""


if __name__ == "__main__":
    from _env import client

    with client() as ug:
        print(main(ug, openai.OpenAI()))
