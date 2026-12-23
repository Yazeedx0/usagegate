import openai
from openai.types.chat import ChatCompletionMessageParam

import usagegate
from usagegate_core.providers import adapter_for


def main(ug: usagegate.Client, client: openai.OpenAI) -> int:
    """The core API for calls without a binding: reserve, run attempts, settle usage.

    Each attempt of the loop is admitted (top-up if needed) and durably recorded before the
    request is sent; failures are classified and retried under the chosen retry profile.
    """
    messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": "hi"}]
    request = {"model": "gpt-4o-mini", "messages": messages, "max_tokens": 16}
    bound = ug.fetch_quote("openai", "chat.completions", request)
    sdk = client.with_options(max_retries=0)  # UsageGate owns retries
    with ug.reserve(bound, tags={"team": "batch"}) as reservation:
        for attempt in reservation.attempts(profile=usagegate.retry.OPENAI, max_retries=2):
            with attempt:
                reply = sdk.chat.completions.create(
                    model="gpt-4o-mini", messages=messages, max_tokens=16
                )
        usage = adapter_for("openai", "chat.completions").respond(reply)
        reservation.settle(usage, http_status=200)
    return bound.hold_nano


if __name__ == "__main__":
    from _env import client

    with client() as ug:
        print("bound:", main(ug, openai.OpenAI()), "nano-USD")
