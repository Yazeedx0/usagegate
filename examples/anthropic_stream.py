import anthropic

import usagegate


def main(ug: usagegate.Client, client: anthropic.Anthropic) -> int:
    """A guarded stream: settled when it ends, however it ends (exhausted, closed, failed)."""
    events = 0
    with ug.anthropic.messages_stream(
        client,
        tags={"team": "support"},
        model="claude-3-5-haiku-latest",
        max_tokens=64,
        messages=[{"role": "user", "content": "Count to three."}],
    ) as stream:
        for _event in stream:  # native anthropic stream events, unbuffered
            events += 1
    return events


if __name__ == "__main__":
    from _env import client

    with client() as ug:
        print(main(ug, anthropic.Anthropic()), "events")
