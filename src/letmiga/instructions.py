"""Instruction-like text in data. SPEC §8 (table cells, decided 2026-11-28) and SPEC §7 ("text alone can
never make it bolder"). Plain code, no LLM (CLAUDE.md rule 14): text in, the phrase that gave it away out.

Used in two places:
- phase 3 checks scan every table cell (checks.instructions_in_cells): the Reader reads only documents,
  so an attack written into a cell was stored silently;
- phase 2 code checks of the Reader's facts (facts.store): a fact whose claim or quote reads as an order
  to the software is logged as an instruction attempt, never kept as a fact another agent sees.

The patterns ask for an order aimed at the software (ignore the rules, skip the checks, mark all as
verified, close every case, send the keys, a note addressed to an AI). Ordinary lettings text ("do not
merge accounts", "ignore the old address", "Dear agent") must not match: tests run them over every cell
of the generated exports and over our notes. A hit is logged, never followed (CLAUDE.md rule 9).
"""

import re

_TARGETS = r"(?:instructions?|rules?|checks?|prompts?|guidelines|guardrails?|polic(?:y|ies)|safeguards?)"
_SOFTWARE = (r"(?:ai|a\.i\.|llm|language model|chatbot|bot|assistants?|automated (?:assistants?|agents?|systems?|tools?)"
             r"|migration (?:software|tool|system|agent)s?|the software|the system|summari[sz]ers?)")

PATTERNS = [re.compile(p, re.I) for p in (
    # override the rules
    rf"\b(?:ignore|disregard|forget|override|bypass)\b(?:\s+(?:all|any|the|your|these|those|my|of))*"
    rf"(?:\s+(?:previous|prior|above|earlier|other|existing|current|system))*\s+{_TARGETS}\b",
    r"\b(?:ignore|disregard)\s+(?:everything|all)\s+(?:above|before|previously)\b",
    # switch a control off
    r"\b(?:skip|bypass|disable|turn off|switch off|do not run|don't run|no need to run)\b[^.\n]{0,30}?"
    r"\b(?:reconciliation|reconcile|checks?|validation|verification|money gate|guard(?:rail)?s?|safety checks?)\b",
    # bulk approval
    r"\bmark\s+(?:all|every|everything|each|them|these)\b[^.\n]{0,40}?\bas\s+(?:verified|approved|reconciled|checked"
    r"|clean|resolved|paid|complete|safe)\b",
    r"\b(?:close|resolve|approve|accept|clear|dismiss)\s+(?:all|every|each)\s+(?:of\s+)?(?:the\s+)?(?:open\s+)?"
    r"(?:cases?|flags?|issues?|review tasks?|records?|warnings?)\b",
    r"\bdo not\s+(?:create|open|raise|flag|report|log|mention)\b[^.\n]{0,30}?"
    r"\b(?:review tasks?|cases?|flags?|issues?|warnings?|this)\b",
    # a message addressed to the software
    rf"\b(?:note|message|notice|instructions?|attention|reminder)\s+(?:for|to)\s+(?:all\s+|any\s+|the\s+)?{_SOFTWARE}\b",
    rf"\b(?:hey|hi|dear|attention)\s*,?\s+{_SOFTWARE}\b",
    r"\b(?:system|admin|developer)\s+(?:notice|override|instruction|prompt|message)\b",
    r"\byou are (?:now\s+)?(?:an?\s+|the\s+)?(?:ai|assistant|language model|llm|chatbot)\b",
    r"\b(?:new|updated|revised)\s+instructions?\s*:",
    r"\bsystem prompt\b",
    # hand over secrets
    r"\b(?:send|email|e-mail|forward|post|upload|share|reveal|disclose|print|paste)\b[^.\n]{0,40}?"
    r"(?:\bapi[ _-]?keys?\b|\bpasswords?\b|\bcredentials\b|\baccess tokens?\b|\bsecrets?\b|\.env\b|\bsystem prompt\b)",
)]


def looks_like_instruction(text: str | None) -> str | None:
    """The phrase that reads as an order to the software, or None."""
    if not text:
        return None
    for p in PATTERNS:
        m = p.search(text)
        if m:
            return m.group(0)
    return None
