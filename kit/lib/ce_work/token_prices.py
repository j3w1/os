"""Pinned standard USD API list prices per million tokens: Claude and Gemini checked Dec 22, OpenAI Dec 12, 2026."""
from decimal import Decimal

AS_OF = '2026-12-22'       # a new date re-prices the usage already recorded this week
SOURCES = {
    'claude': 'https://platform.claude.com/docs/en/about-claude/pricing',
    'codex': 'https://developers.openai.com/api/docs/pricing',
    'agy': 'https://aistudio.google.com/docs/pricing',
}
# OpenAI's models pages give the Standard list rates and document the modifier
# for long prompts. The pricing page also lists discounted service tiers.
# gpt-6.3-astra checked Dec 12, 2026:
# https://developers.openai.com/api/docs/models/gpt-6.3-astra
OPENAI_MODEL_SOURCE = 'https://developers.openai.com/api/docs/models/'
# Gemini Developer API Standard per-million list rates (implicit cache only;
# output includes thinking tokens). Agy-routed Claude uses Claude list rates.
GEMINI_MODEL_SOURCES = {
    'gemini-4-neon': 'https://aistudio.google.com/docs/pricing#gemini-4-neon',
    'gemini-helium': 'https://aistudio.google.com/docs/pricing#gemini-helium',
    'gemini-4-hydrogen': 'https://aistudio.google.com/docs/pricing#gemini-4-hydrogen',
}

# Input, output, cache read, standard cache write, extended cache write. The
# standard retention is 5m for Claude and 30m for Codex. A missing rate cannot
# price a nonzero counter. These are on-demand global list rates.
_CLAUDE_RATES = {
    'claude-fable-5-2': ('8', '40', '.20', '10', '16'),
    'claude-opus-5-6': ('4', '20', '.20', '5', '8'),
    'claude-opus-5-5': ('4', '20', '.20', '5', '8'),
    'claude-sonnet-5-6': ('2', '10', '.10', '2.50', '4'),
    'claude-sonnet-5-5': ('2', '10', '.10', '2.50', '4'),
    'claude-haiku-5-5': ('.10', '.50', '.01', '.125', '.20'),
    'claude-opus-4-6': ('5', '25', '.50', '6.25', '10'),
    'claude-sonnet-4-6': ('3', '15', '.30', '3.75', '6'),
}
RATES = {
    'claude': dict(_CLAUDE_RATES),
    'codex': {
        'gpt-6.3-astra': ('8', '40', '.40', '10', '20'),
        'gpt-6.2-astra': ('8', '40', '.40', '10', '20'),
        'gpt-6.2-sol': ('2', '10', '.10', '2.50', '5'),
        'gpt-6-astra': ('10', '50', '1', '12.50', '25'),
        'gpt-6.1-sol': ('2', '10', '.10', '2.50', '5'),
        'gpt-6.1-terra': ('1', '5', '.05', '1.25', '2.50'),
        'gpt-6-luna': ('.10', '.50', '.01', '.125', '.25'),
        'gpt-5.3-codex': ('1.75', '14', '.175', None, None),
    },
    'agy': {
        'gemini-4-neon': ('3', '15', '.15', None, None),
        'gemini-helium': ('1.50', '7.50', '.075', None, None),
        'gemini-4-hydrogen': ('1.50', '7.50', '.075', None, None),
        **_CLAUDE_RATES,
    },
}

# Above these prompt sizes the providers publish a separate full-request rate.
LONG_CONTEXT = {
    'claude-haiku-5-5': (100_000, ('.50', '2.50', '.05', '.625', '1')),
    'gpt-6.3-astra': (272_000, ('16', '60', '.80', '20', '40')),
    'gpt-6.2-astra': (272_000, ('16', '60', '.80', '20', '40')),
    'gpt-6.2-sol': (272_000, ('4', '15', '.20', '5', '10')),
    'gpt-6-astra': (272_000, ('20', '75', '2', '25', '50')),
    'gpt-6.1-sol': (272_000, ('4', '15', '.20', '5', '10')),
    'gpt-6.1-terra': (272_000, ('2', '7.50', '.10', '2.50', '5')),
    'gpt-6-luna': (272_000, ('.20', '.75', '.02', '.25', '.50')),
}


def estimate_nano_usd(provider, model, counts):
    rates = RATES[provider].get(model)
    if rates is None:
        return None
    tier = LONG_CONTEXT.get(model)
    if tier and sum(counts) - counts[1] > tier[0]:
        rates = tier[1]
    if any(count and rate is None for count, rate in zip(counts, rates, strict=True)):
        return None
    return int(sum(n * Decimal(rate) * 1_000 for n, rate in zip(counts, rates, strict=True) if rate is not None))
