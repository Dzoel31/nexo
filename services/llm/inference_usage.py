"""Keep per-request context separate from cumulative turn usage."""

from dataclasses import dataclass, field


def _get(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _count(value):
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else None
    )


@dataclass
class InferenceUsage:
    context_window: int
    requests: list[dict] = field(default_factory=list)

    def record(self, response, *, estimated_input, estimated_output):
        usage = _get(response, "usage")
        timings = _get(response, "timings")
        prompt = _count(_get(usage, "prompt_tokens"))
        output = _count(_get(usage, "completion_tokens"))
        cached = _count(_get(_get(usage, "prompt_tokens_details"), "cached_tokens"))
        prompt_n = _count(_get(timings, "prompt_n"))
        cache_n = _count(_get(timings, "cache_n"))
        predicted_n = _count(_get(timings, "predicted_n"))
        if prompt is None and prompt_n is not None and cache_n is not None:
            prompt = prompt_n + cache_n
        if output is None:
            output = predicted_n
        if cached is None:
            cached = cache_n
        input_estimated = prompt is None
        output_estimated = output is None
        prompt = estimated_input if prompt is None else prompt
        output = estimated_output if output is None else output
        if cached is not None and (input_estimated or cached > prompt):
            cached = None
        reported_context = (
            prompt_n + cache_n + predicted_n
            if None not in (prompt_n, cache_n, predicted_n) and prompt_n + cache_n > 0
            else None
        )
        self.requests.append(
            {
                "input_tokens": prompt,
                "output_tokens": output,
                "cached_tokens": cached,
                "input_estimated": input_estimated,
                "output_estimated": output_estimated,
                "context_tokens": reported_context
                if reported_context is not None
                else prompt + output,
                "context_estimated": reported_context is None,
            }
        )

    @property
    def prompt_tokens(self):
        return sum(item["input_tokens"] for item in self.requests)

    @property
    def completion_tokens(self):
        return sum(item["output_tokens"] for item in self.requests)

    def snapshot(self):
        return {
            "context_window": self.context_window,
            "requests": [dict(item) for item in self.requests],
        }
