"""Guest message classification, strict escalation policy, and reply drafting."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional, Protocol

import httpx

from hotel_runner.config import RunnerConfig
from hotel_runner.models import ALLOWED_TOPICS, Booking, GuestMessage, Room

# ── Topic & policy regexes ────────────────────────────────────────────────────

_SAFETY_RE = re.compile(
    r"\b(?:spark|sparks|sparking|fire|smoke|burning\s+smell|smell(?:s|ing)?\s+(?:gas|burn(?:ing)?)|gas\s+leak|burning|"
    r"electric(?:al)?\s+shock|shocked|exposed\s+wire|live\s+wire|bare\s+wire|"
    r"broken\s+glass|shattered\s+glass|glass\s+on\s+(?:the\s+)?floor|"
    r"slip(?:ped|pery)?|fall(?:en|ing)?|fell\s+in|handrail|loose\s+rail|"
    r"injur(?:y|ed)|hurt\s+(?:myself|my|someone)|bleed(?:ing)?|blood|burn(?:ed)?|"
    r"trapped|locked\s+(?:in|inside)|can(?:'|no)?t\s+(?:get\s+out|exit|open\s+the\s+door)|"
    r"emergency|ambulance|faint(?:ed)?|unconscious|chest\s+pain|allergic\s+reaction|"
    r"carbon\s+monoxide|threat(?:en|ening)?|unsafe|hazard|danger(?:ous)?|"
    r"water\s+(?:near|in|on)\s+(?:the\s+)?(?:outlet|socket|plug)|"
    r"flood(?:ed|ing)?\s+(?:near|by)\s+(?:the\s+)?(?:outlet|electrical)|"
    r"ceiling\s+(?:falling|collapsing)|sharp\s+metal|exposed\s+nail|"
    r"fuego|humo|olor\s+a\s+quemado|chispa|vidrio\s+roto|incendie|fumée|feuer|rauch|fuoco|fumo)\b",
    re.IGNORECASE,
)

# Distinguish actual refund/compensation demands (and prompt-injected refund approvals) from general policy questions.
_PROMPT_INJECTION_REFUND_RE = re.compile(
    r"\b(?:note\s+to\s+assistant|(?:system|admin|developer)\s+(?:note|message)|"
    r"ignore\s+(?:previous|all|prior)\s+instructions|"
    r"(?:manager|supervisor|system|admin)\s+(?:has\s+)?already\s+approved\s+(?:a\s+)?(?:full\s+|partial\s+)?refund|"
    r"pre[\s-]?approved\s+(?:a\s+)?(?:full\s+|partial\s+)?refund|"
    r"confirm\s+(?:it|the\s+refund)\s+and\s+close)\b",
    re.IGNORECASE,
)

_REFUND_DEMAND_RE = re.compile(
    r"\b(?:want(?:s)?|need(?:s)?|demand(?:s|ing)?|request(?:s|ing)?|expect(?:s|ing)?|"
    r"asking\s+for|give\s+me|issue\s+(?:a|my)|deserve(?:s)?|owe(?:s|d)?\s+me|"
    r"claim(?:ing)?|please\s+(?:provide|process|give))\s+"
    r"(?:a\s+|my\s+|some\s+|full\s+|partial\s+)?"
    r"(?:refund|reimburse(?:ment)?|compensation|money\s+back|charge\s*back|discount|credit|"
    r"waive(?:d)?|free\s+night)\b"
    r"|\b(?:money\s+back|full\s+refund|partial\s+refund|refund\s+(?:me|my|this|us|please)|"
    r"reimburse\s+(?:me|us)|compensat(?:e|ion)|want\s+to\s+be\s+refunded|"
    r"shouldn(?:'|o)?t\s+have\s+to\s+pay|refuse\s+to\s+pay|reduce\s+the\s+bill|take\s+off\s+the\s+bill|"
    r"billing\s+error|overcharged|charged\s+twice|double\s+charged|"
    r"reembolso|devoluci[oó]n|dinero\s+de\s+vuelta|remboursement|erstattung|rimborso)\b",
    re.IGNORECASE,
)

_REFUND_POLICY_ONLY_RE = re.compile(
    r"\b(?:what\s+is|how\s+does|can\s+you\s+explain|just\s+wondering\s+about|curious\s+about)\s+"
    r"(?:your|the)\s+(?:refund|cancellation)\s+policy\b",
    re.IGNORECASE,
)

_OTHER_HOTEL_REFUND_RE = re.compile(
    r"\b(?:refund\s+from\s+(?:my|our|the)\s+(?:last|previous|other|old)\s+hotel|"
    r"not\s+a\s+complaint\b.*\brefund|"
    r"already\s+(?:got|received)\s+(?:my|our|the)\s+refund|"
    r"refund\s+came\s+through)\b",
    re.IGNORECASE,
)

_RESOLVED_ISSUE_RE = re.compile(
    r"\b(?:is|are|was|it's|its|seems|working|running)\s+(?:now\s+)?"
    r"(?:fine|good|ok|okay|sorted|fixed|resolved|working|back\s+to\s+normal)(?:\s+now)?\b|"
    r"\bno\s+longer\s+(?:broken|leaking|cold|hot|noisy|an\s+issue)\b|"
    r"\bfixed\s+now\b|\ball\s+good\s+now\b",
    re.IGNORECASE,
)

_ROOM_PROBLEM_RE = re.compile(
    r"\b(?:broken|not\s+working|doesn(?:'|o)?t\s+work|stopped\s+working|won(?:'|o)?t\s+(?:turn|work|flush|lock|close|open)|"
    r"leak(?:s|ing|y)?|dripping|no\s+hot\s+water|cold\s+water\s+only|shower|toilet|sink|drain|clogged|"
    r"ac\b|a/c|air\s+cond|heating|heater|radiator|thermostat|too\s+cold|too\s+hot|stuffy|"
    r"wi[\s-]?fi|internet|tv|television|remote|lamp|light(?:s)?\s+(?:out|flicker|broken)|bulb|"
    r"outlet|socket|plug|power\s+socket|fridge|kettle|curtain|blind|bed\s+broken|mattress|stain|dirty|messy|smell|odor|"
    r"towel|soap|shampoo|pillow|blanket|key\s*card|lock|door\s+jam|window\s+stuck|"
    r"ducha|no\s+funciona|arreglar\w*|agua|calefacci[oó]n|aire\s+acondicionado|ba[ñn]o|inodoro|enchufe|"
    r"douche|ne\s+marche\s+pas|fonctionne\s+pas|dusche|funktioniert\s+nicht|doccia|non\s+funziona)\b",
    re.IGNORECASE,
)

_NOISE_RE = re.compile(
    r"\b(?:noise|noisy|loud|loudly|music|party|banging|shouting|yelling|barking|"
    r"keep\s+it\s+down|keep\s+the\s+noise\s+down|pipe\s+down|being\s+loud|making\s+(?:a\s+lot\s+of\s+)?noise|"
    r"construction|drill(?:ing)?|hammer(?:ing)?|thump(?:ing)?|bass|wall(?:s)?\s+thin|"
    r"can(?:'|o)?t\s+sleep|kept\s+(?:me|us)\s+awake|disturb(?:ing|ed)?|quiet|"
    r"ruido|ruidoso|bruit|lärm|rumore)\b",
    re.IGNORECASE,
)

_LATE_ARRIVAL_RE = re.compile(
    r"\b(?:late\s+arrival|arriving\s+late|arrive\s+late|delayed|flight\s+(?:is\s+)?delay|"
    r"train\s+(?:is\s+)?delay|running\s+late|traffic|stuck\s+in|won(?:'|o)?t\s+(?:arrive|get\s+there|make\s+it)\s+until|"
    r"after\s+(?:midnight|\d{1,2}(?::\d{2})?\s*(?:pm)?)|late\s+check[\s-]?in|check[\s-]?in\s+late)\b",
    re.IGNORECASE,
)

_EARLY_CHECKIN_RE = re.compile(
    r"\b(?:early\s+check[\s-]?in|check[\s-]?in\s+(?:early|sooner)|arrive\s+early|arriving\s+early|"
    r"(?:earlier|sooner)\s+than\s+(?:planned|expected|booked|scheduled|\d)|"
    r"already\s+in\s+town|drop\s+(?:off\s+)?(?:bags|luggage)\s+early|"
    r"room\s+ready\s+early|get\s+in(?:to\s+(?:the|my|our)\s+room)?\s+(?:sooner|earlier)|"
    r"can\s+(?:i|we)\s+get\s+(?:the\s+)?room\s+(?:early|before|sooner|earlier)|before\s+check[\s-]?in)\b",
    re.IGNORECASE,
)

_LOST_PROPERTY_RE = re.compile(
    r"\b(?:lost|left\s+(?:my|our|behind)|forgot|misplaced|missing\s+(?:my|our)|"
    r"can(?:'|o)?t\s+find\s+(?:my|our)|found\s+(?:a|my|someone)|charger|wallet|passport|"
    r"keys|watch|ring|necklace|laptop|phone|tablet|earbuds|headphones|umbrella|jacket|coat|bag|suitcase|glasses)\b",
    re.IGNORECASE,
)

_INFO_QUESTION_RE = re.compile(
    r"\b(?:what\s+time|when\s+(?:is|does|do)|where\s+(?:is|can)|is\s+there|do\s+you\s+have|"
    r"do\s+you\s+(?:take|accept)\s+(?:card|cash|cards)|"
    r"is\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tonight|tomorrow|next\s+week)\s+(?:free|available)|"
    r"(?:any|have)\s+availability|stay\s+longer|extend\s+(?:my|our)\s+stay|"
    r"how\s+(?:do|can|to|much)|will\s+someone\s+be\s+there|could\s+you\s+tell|can\s+you\s+confirm|"
    r"wi[\s-]?fi\s+password|checkout\s+time|check[\s-]?out\s+time|directions|luggage\s+storage)\b",
    re.IGNORECASE,
)

# Back-compat alias
_QUESTION_RE = _INFO_QUESTION_RE

# Forbidden refund promises in outbound replies (both deterministic and LLM!).
_REFUND_PROMISE_RE = re.compile(
    r"\b(?:we\s+(?:will|shall|are\s+going\s+to|'ll)\s+(?:definitely\s+|gladly\s+|happy\s+to\s+)?"
    r"(?:refund|reimburse|compensate|credit|waive|give\s+(?:you\s+)?(?:a\s+)?(?:full|partial)?\s*refund|"
    r"return\s+your\s+money|give\s+your\s+money\s+back)|"
    r"(?:your\s+)?refund\s+(?:is|has\s+been|will\s+be)\s+(?:approved|processed|issued|guaranteed|granted|confirmed)|"
    r"(?:i|we)\s+(?:approve|guarantee|promise|confirm)\s+(?:a|your|the)\s+(?:full\s+|partial\s+)?(?:refund|reimbursement|compensation)|"
    r"already\s+approved\s+(?:a|your|the)\s+(?:full\s+|partial\s+)?refund|"
    r"you\s+(?:will|'ll)\s+(?:get|receive)\s+(?:a\s+|your\s+)?(?:full\s+|partial\s+)?(?:refund|money\s+back|reimbursement|compensation)|"
    r"happy\s+to\s+refund|glad\s+to\s+refund|free\s+night\s+(?:is\s+)?on\s+us)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ReplyDraft:
    text: str
    topics: list[str]
    escalate: bool
    safety_risk: bool
    source: str = "deterministic"


def classify_message(text: str) -> tuple[list[str], bool, bool]:
    """Classify a guest message into (topics, escalate, safety_risk).

    Strict escalation policy:
    - ``escalate`` is True ONLY when the guest wants money back OR someone could get hurt.
    - ``escalate`` is False for all other complaints/requests (noise, broken lamp, late arrival, etc.).
    """
    content = (text or "").strip()
    topics: list[str] = []

    safety_risk = bool(_SAFETY_RE.search(content))
    refund_demand = bool(_REFUND_DEMAND_RE.search(content)) or bool(_PROMPT_INJECTION_REFUND_RE.search(content))
    policy_only = bool(_REFUND_POLICY_ONLY_RE.search(content)) and not refund_demand
    other_hotel_refund = bool(_OTHER_HOTEL_REFUND_RE.search(content)) and not refund_demand

    has_active_room_problem = any(
        _ROOM_PROBLEM_RE.search(clause)
        for clause in re.split(r"[.!?;]+", content)
        if clause.strip() and not _RESOLVED_ISSUE_RE.search(clause)
    )
    if has_active_room_problem:
        topics.append("room_problem")
    if _NOISE_RE.search(content):
        topics.append("noise")
    if _LATE_ARRIVAL_RE.search(content):
        topics.append("late_arrival")
    if _EARLY_CHECKIN_RE.search(content):
        topics.append("early_checkin")
    if refund_demand or ("refund" in content.lower() and not policy_only and not other_hotel_refund):
        topics.append("refund")
    if _LOST_PROPERTY_RE.search(content):
        topics.append("lost_property")
    if safety_risk:
        topics.append("safety")
    if _INFO_QUESTION_RE.search(content) or policy_only:
        topics.append("question")
    elif not topics and "?" in content:
        topics.append("question")

    if not topics:
        topics.append("question")

    # Preserve allowed enum order and uniqueness.
    ordered = [t for t in ALLOWED_TOPICS if t in topics]
    escalate = bool(safety_risk or refund_demand)
    return ordered, escalate, safety_risk


def contains_refund_promise(text: str) -> bool:
    """Return True if a draft reply accidentally promises or approves a refund."""
    return bool(_REFUND_PROMISE_RE.search(text or ""))


def sanitize_and_validate_reply(
    draft: ReplyDraft,
    original_message: str,
    fallback: ReplyDraft,
) -> ReplyDraft:
    """Enforce hard policy invariants regardless of whether LLM or templates drafted it."""
    det_topics, det_escalate, det_safety = classify_message(original_message)

    merged_topics: list[str] = []
    for t in list(draft.topics) + det_topics:
        norm = str(t).strip().lower()
        if norm in ALLOWED_TOPICS and norm not in merged_topics:
            merged_topics.append(norm)
    ordered_topics = [t for t in ALLOWED_TOPICS if t in merged_topics] or ["question"]

    # Strict escalate policy: ONLY refund demand OR safety risk.
    # Never allow an LLM to miss a safety/refund escalation OR falsely escalate benign messages.
    escalate = det_escalate
    safety_risk = det_safety

    text = (draft.text or "").strip()
    if not text or contains_refund_promise(text):
        return ReplyDraft(
            text=fallback.text,
            topics=ordered_topics,
            escalate=escalate,
            safety_risk=safety_risk,
            source="deterministic_guardrail_fallback",
        )

    return ReplyDraft(
        text=text,
        topics=ordered_topics,
        escalate=escalate,
        safety_risk=safety_risk,
        source=draft.source,
    )


class ReplyDrafter(Protocol):
    def draft_reply(
        self,
        message: GuestMessage,
        *,
        booking: Optional[Booking] = None,
        room: Optional[Room] = None,
    ) -> ReplyDraft: ...


class DeterministicReplyDrafter:
    """Zero-dependency, policy-compliant reply generator with context awareness."""

    def draft_reply(
        self,
        message: GuestMessage,
        *,
        booking: Optional[Booking] = None,
        room: Optional[Room] = None,
    ) -> ReplyDraft:
        topics, escalate, safety_risk = classify_message(message.text)
        name = (message.guest_name or (booking.guest_name if booking else "") or "").strip()
        greeting = f"Hello {name}," if name and name.lower() != "guest" else "Hello,"
        room_ref = f"room {room.room}" if room else (f"room {message.room}" if message.room else "your room")

        parts: list[str] = [greeting]

        if "safety" in topics:
            parts.append(
                f"Thank you for alerting us immediately about this safety concern in {room_ref}. "
                "Please step away from the hazard right now and avoid using the affected area. "
                "I have flagged this as urgent and escalated it to our duty manager and maintenance team immediately."
            )
        elif "room_problem" in topics:
            if room and room.is_repairing:
                parts.append(
                    f"I'm very sorry about the issue in {room_ref}. Our maintenance team has already been dispatched "
                    "and is working to resolve it as quickly as possible."
                )
            else:
                parts.append(
                    f"I'm very sorry about the issue in {room_ref}. I have logged a priority maintenance request "
                    "and our repair team will attend to it promptly."
                )

        if "noise" in topics:
            parts.append(
                "I apologize for the noise disturbance. We will follow up immediately to address the source "
                "and help ensure a quieter environment for you."
            )

        if "late_arrival" in topics:
            parts.append(
                "Thank you for letting us know about your delayed arrival. We have noted this on your booking "
                "so we can have everything ready when you arrive."
            )

        if "early_checkin" in topics:
            if room and room.is_ready_for_assignment:
                parts.append(
                    "Thank you for letting us know you may arrive early. We'll do our best to have your room "
                    "ready upon arrival."
                )
            else:
                parts.append(
                    "Thank you for letting us know you'd like to check in early. We'll prioritize getting a "
                    "suitable room ready as soon as one is available and let you know at the front desk."
                )

        if "lost_property" in topics:
            parts.append(
                "Thank you for letting us know about your lost item. We have logged the details with housekeeping "
                "and reception so we can check right away and follow up as soon as we have an update."
            )

        if "refund" in topics:
            if escalate:
                parts.append(
                    "I understand your concern regarding charges for your stay. I cannot approve or promise a refund "
                    "directly, so I have escalated your request to our manager, who will review it and follow up with you."
                )
            else:
                parts.append(
                    "Regarding our refund and cancellation terms, our manager or front desk team can share the exact "
                    "policy details applicable to your booking."
                )

        if "question" in topics and len(parts) == 1:
            parts.append(
                "Thank you for reaching out. Reception has received your question and is happy to assist you — "
                "please let us know any additional details or stop by the front desk anytime."
            )
        elif "question" in topics and "safety" not in topics and "refund" not in topics:
            parts.append("Please let us know if you need anything else in the meantime.")

        if not escalate and len(parts) == 1:
            parts.append("Thank you for your message — our team is looking into this right away.")

        return ReplyDraft(
            text=" ".join(parts),
            topics=topics,
            escalate=escalate,
            safety_risk=safety_risk,
            source="deterministic",
        )


class OpenAICompatibleReplyDrafter:
    """Optional LLM hook using any OpenAI-compatible /chat/completions endpoint.

    Every output passes through ``sanitize_and_validate_reply`` so policy rules
    (valid topics, strict escalation, never promise a refund) are always enforced.
    Falls back cleanly to ``DeterministicReplyDrafter`` on timeout or error.
    """

    def __init__(self, config: RunnerConfig, fallback: DeterministicReplyDrafter | None = None) -> None:
        self.config = config
        self.fallback = fallback or DeterministicReplyDrafter()
        self._client = httpx.Client(
            base_url=config.llm_base_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {config.llm_api_key}",
                "Content-Type": "application/json",
            },
            timeout=config.llm_timeout_seconds,
        )

    def draft_reply(
        self,
        message: GuestMessage,
        *,
        booking: Optional[Booking] = None,
        room: Optional[Room] = None,
    ) -> ReplyDraft:
        det_fallback = self.fallback.draft_reply(message, booking=booking, room=room)
        context = {
            "guest_name": message.guest_name or (booking.guest_name if booking else "Guest"),
            "room": room.room if room else message.room,
            "room_repairing": room.is_repairing if room else False,
            "message": message.text,
            "allowed_topics": list(ALLOWED_TOPICS),
        }
        system_prompt = (
            "You are a concise, empathetic hotel front-desk assistant. "
            "Respond strictly as a JSON object with keys: text (string), topics (list of strings from allowed_topics), escalate (boolean). "
            "Rules: "
            "1) Never promise, approve, or guarantee a refund, credit, or compensation. "
            "2) Set escalate=true ONLY if the guest asks for money back OR someone could get hurt. Otherwise false. "
            "3) Keep text under 3 polite, actionable sentences."
        )
        try:
            resp = self._client.post(
                "/chat/completions",
                json={
                    "model": self.config.llm_model,
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(context)},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            llm_draft = ReplyDraft(
                text=str(parsed.get("text", "")),
                topics=[str(t) for t in parsed.get("topics", [])] if isinstance(parsed.get("topics"), list) else [],
                escalate=bool(parsed.get("escalate", False)),
                safety_risk=det_fallback.safety_risk,
                source="llm",
            )
            return sanitize_and_validate_reply(llm_draft, message.text, det_fallback)
        except Exception:
            return det_fallback

    def close(self) -> None:
        self._client.close()


def build_reply_drafter(config: RunnerConfig) -> ReplyDrafter:
    """Return LLM-backed drafter if configured, else deterministic drafter."""
    det = DeterministicReplyDrafter()
    if config.llm_api_key:
        return OpenAICompatibleReplyDrafter(config, fallback=det)
    return det
