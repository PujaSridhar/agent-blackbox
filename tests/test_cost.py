from __future__ import annotations

from blackbox.events import Usage
from blackbox.pricing import lookup


def test_cache_write_tiers_are_priced_differently():
    price = lookup("claude-opus-5")
    assert price.write_1h_rate() > price.write_5m_rate() > price.input
    assert price.write_5m_rate() == price.input * 1.25
    assert price.write_1h_rate() == price.input * 2.0


def test_cache_read_is_far_cheaper_than_input():
    price = lookup("claude-opus-5")
    assert price.read_rate() == price.input * 0.1


def test_published_cache_read_overrides_the_default():
    # Opus 5.5 publishes $0.20, which is not 0.1x of its $4.00 input rate.
    price = lookup("claude-opus-5-5")
    assert price.read_rate() == 0.20
    assert price.read_rate() != price.input * 0.1


def test_unknown_model_is_not_guessed():
    assert lookup("some-future-model-9") is None


def test_unpriced_tokens_make_the_total_a_floor(analysis):
    cost = analysis.cost
    assert not cost.is_complete
    assert "some-future-model-9" in cost.unpriced_models
    assert cost.unpriced_tokens > 0


def test_spend_is_attributed_per_branch(analysis):
    by_branch = analysis.cost.by_branch
    assert "main" in by_branch and "subagent-1" in by_branch
    # The subagent ran on a cheaper model: its spend is real but small, and it
    # must not be folded into the main thread.
    assert by_branch["subagent-1"] > 0
    assert by_branch["main"] > by_branch["subagent-1"]
    assert abs(sum(by_branch.values()) - analysis.cost.total_usd) < 1e-9


def test_one_hour_cache_share_is_reported(analysis):
    assert 0.0 < analysis.cost.cache_write_1h_usd_share <= 1.0


def test_usage_adds_componentwise():
    a = Usage(input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_1h_tokens=4)
    b = Usage(input_tokens=10, output_tokens=20, cache_read_tokens=30, cache_write_1h_tokens=40)
    total = a + b
    assert (total.input_tokens, total.output_tokens) == (11, 22)
    assert total.cache_read_tokens == 33
    assert total.cache_write_1h_tokens == 44


# --- OpenAI rates, and the vendor difference in how caching is billed ------

def test_a_codex_run_is_priced_rather_than_reported_as_zero():
    """The regression this guards: Codex was a first-class adapter whose runs
    all reported $0.00, because the price table only held Anthropic models."""
    from blackbox import analyze

    run = analyze("tests/fixtures/codex.jsonl")
    assert run.cost.total_usd > 0
    assert run.cost.unpriced_tokens == 0


def test_openai_rates_match_the_published_table():
    """Spot checks against developers.openai.com/api/docs/pricing, Standard
    tier, short context, as read on 2026-12-07."""
    from blackbox import pricing

    cases = {
        "gpt-5.3-codex": (1.75, 0.175, 14.00),
        "gpt-5.4": (2.50, 0.25, 15.00),
        "gpt-5": (1.25, 0.125, 10.00),
        "gpt-5-nano": (0.05, 0.005, 0.40),
        "gpt-6.1-sol": (2.00, 0.10, 10.00),
    }
    for model, (inp, cached, output) in cases.items():
        price = pricing.lookup(model)
        assert price is not None, model
        assert price.input == inp, model
        assert price.read_rate() == cached, model
        assert price.output == output, model


def test_openai_entries_do_not_inherit_anthropic_cache_write_rates():
    """OpenAI publishes no cache-write charge, so a write is ordinary input.
    Leaving these to the defaults would bill them at 1.25x and 2.0x input,
    which is Anthropic's rule and not a fact about OpenAI."""
    from blackbox import pricing

    openai_models = [m for m in pricing.PRICES if m.startswith("gpt")]
    assert openai_models
    for model in openai_models:
        price = pricing.lookup(model)
        assert price.write_5m_rate() == price.input, model
        assert price.write_1h_rate() == price.input, model


def test_openai_cache_reads_are_published_not_derived():
    """Anthropic's 0.1x default happens to match some OpenAI rates and not
    others, so every OpenAI entry carries the published number explicitly."""
    from blackbox import pricing

    for model in [m for m in pricing.PRICES if m.startswith("gpt")]:
        assert pricing.lookup(model).cache_read is not None, model


def test_models_without_a_published_cache_rate_stay_unpriced():
    """The -pro models publish input and output but no cached-input rate.
    Guessing one would mean applying a convention that may not hold."""
    from blackbox import pricing

    for model in ["gpt-5-pro", "gpt-5.4-pro", "gpt-5.5-pro", "gpt-5.2-pro"]:
        assert pricing.lookup(model) is None, model



def test_runtime_overrides_do_not_leak_into_the_next_run():
    """OVERRIDES is module state. Installing it only when non-empty meant one
    analysis with --prices silently repriced every analysis after it in the
    same process."""
    from blackbox import analyze, pricing

    baseline = analyze("tests/fixtures/codex.jsonl").cost.total_usd
    nonsense = analyze(
        "tests/fixtures/codex.jsonl",
        price_overrides={"gpt-5.4": {"input": 999.0, "output": 999.0}},
    ).cost.total_usd
    assert nonsense > baseline

    after = analyze("tests/fixtures/codex.jsonl").cost.total_usd
    assert after == baseline
    assert pricing.OVERRIDES == {}
