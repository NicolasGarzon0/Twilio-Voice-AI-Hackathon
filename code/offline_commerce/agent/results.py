"""Compares what businesses offered, and says what to do after each call.

The wording is for the person, so Claude and a results card can both show it as it is.
"""

from collections.abc import Container
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import BaseModel, Field

from offline_commerce.agent.brief import dollars

# Prices change, so an older quote has to be asked for again.
QUOTE_DAYS = 7


def expiry(quote: dict) -> datetime:
    return datetime.fromisoformat(quote["created_at"]) + timedelta(days=QUOTE_DAYS)


def expired(quote: dict | None) -> bool:
    return quote is not None and expiry(quote) < datetime.now(UTC)


class Offer(BaseModel):
    business: str
    quote_id: UUID | None = Field(
        description="For place_order. Null when the offer is not firm, so it cannot be ordered"
    )
    price: float | None
    over_budget_by: float | None = Field(description="In dollars. Null when it fits, or no budget")
    ready_by: str | None
    meets_deadline: bool | None = Field(
        description="Null when there is no deadline or it is unclear"
    )
    deposit: str | None
    offered_instead: str | None = Field(
        description="What they offer when it is not what the user asked for. Point this out"
    )
    missing: list[str] = Field(description="What the business has not said yet")


class Comparison(BaseModel):
    offers: list[Offer]
    suggested_quote_id: UUID | None = Field(description="The offer that fits best, if one does")
    suggestion: str | None = Field(
        description="Why that offer, or why none. Null while a call is going on"
    )


def answered(contact: dict) -> str:
    """What the person already told the business through the agent, to follow another sentence."""
    said = [
        f'you were asked "{q["body"]}" and answered "{q["answer"]}"'
        for q in contact.get("questions") or []
        if q["answer"]
    ]
    return f" During the call {', and '.join(said)}." if said else ""


def business_of(contact: dict) -> str:
    # The id is gone when a reload of the listings deleted the business.
    return contact["business_id"] or contact["business_name"]


def compare(request: dict, contacts: list[dict]) -> Comparison | None:
    """The latest offer of each business. None without offers, or once something was ordered."""
    latest: dict[str, dict] = {}
    # Oldest first, so a later call to a business replaces what it said before.
    for contact in contacts:
        match contact["outcome"]:
            case "ordered" | "unclear":
                return None
            case "quoted" | "changed" | "follow_up" if contact["quotes"]:
                latest[business_of(contact)] = contact
            case "unavailable" | "declined" | "wrong_number":
                latest.pop(business_of(contact), None)
    if not latest:
        return None
    offers = [offer_of(request, contact) for contact in latest.values()]
    if any(contact["status"] != "finished" for contact in contacts):
        return Comparison(offers=offers, suggested_quote_id=None, suggestion=None)
    best, suggestion = suggest(offers, has_deadline=bool(request["needed_by"]))
    if best:
        suggestion += answered(list(latest.values())[offers.index(best)])
    return Comparison(
        offers=offers, suggested_quote_id=best and best.quote_id, suggestion=suggestion
    )


def offer_of(request: dict, contact: dict) -> Offer:
    quote, budget = contact["quotes"], request["budget"]
    price = quote["price"]
    said_yes, too_old = contact["outcome"] != "follow_up", expired(quote)
    late_or_not = request["needed_by"] and quote["ready_by"] and quote["meets_deadline"] is None
    missing = [
        *(["a firm yes"] if not said_yes else []),
        *(["a new quote, because this one expired"] if too_old else []),
        *(["the total price"] if price is None else []),
        *(["when it would be ready"] if not quote["ready_by"] else []),
        *(["whether it is ready in time"] if late_or_not else []),
        *(["whether there is a deposit"] if not quote["deposit"] else []),
        *quote["open_questions"],
    ]
    over = None not in (price, budget) and price > budget
    return Offer(
        business=contact["business_name"],
        quote_id=quote["quote_id"] if said_yes and not too_old else None,
        price=price,
        over_budget_by=round(price - budget, 2) if over else None,
        ready_by=quote["ready_by"],
        meets_deadline=quote["meets_deadline"],
        deposit=quote["deposit"],
        offered_instead=quote.get("offered_instead"),
        missing=missing,
    )


def suggest(offers: list[Offer], has_deadline: bool) -> tuple[Offer | None, str]:
    firm = [offer for offer in offers if offer.quote_id]
    if not firm:
        return (
            None,
            "Nobody has made an offer that can be ordered now, so there is nothing to pick.",
        )
    priced = [offer for offer in firm if offer.price is not None]
    if not priced:
        return None, "Nobody gave one total price, so there is no fair way to pick."
    in_time = [offer for offer in priced if offer.meets_deadline is not False]
    if not in_time:
        return None, (
            "Nobody can have it ready in time at a price they gave. Choose a later time, or ask "
            "other businesses."
        )

    # What was asked for goes before anything else, however cheap that is.
    as_asked = [offer for offer in in_time if not offer.offered_instead]

    def rank(offer: Offer) -> tuple:
        return has_deadline and not offer.meets_deadline, offer.price, len(offer.missing)

    best = min(as_asked or in_time, key=rank)
    price = dollars(best.price)
    if len(firm) == 1:
        reason = f"the only offer that can be ordered now, at {price}."
    elif as_asked and len(as_asked) < len(in_time):
        reason = f"the best offer for exactly what you asked for, at {price}."
    elif has_deadline and best.meets_deadline:
        reason = f"the lowest price that is ready in time, at {price}."
    elif any(offer.price < best.price for offer in priced):
        reason = f"the lowest price that may be ready in time, at {price}."
    else:
        reason = f"the lowest price, at {price}."
    if best.offered_instead:
        reason += f" It is not exactly what you asked for, but {best.offered_instead}."
    if best.over_budget_by:
        reason += f" It is {dollars(best.over_budget_by)} over budget."
    if best.missing:
        reason += f" Still to check: {', '.join(best.missing)}."
    return best, f"{best.business}: {reason}"


def next_steps(contacts: list[dict], tried_again: Container[str] = ()) -> list[str | None]:
    """The next step after each call, only where a later call has not changed it.

    `tried_again` has the ids of missed calls whose next try is planned.
    """
    latest = {business_of(contact): contact for contact in contacts}
    ordered = [contact for contact in contacts if contact["outcome"] in ("ordered", "unclear")]
    current = ordered or list(latest.values())
    if ordered and contacts[-1].get("follow_up"):
        current = [*ordered, contacts[-1]]
    return [
        None
        if not any(contact is one for one in current)
        else after_missed(contact)
        if tried_again and contact["id"] in tried_again
        else next_step(contact)
        for contact in contacts
    ]


def after_missed(contact: dict) -> str:
    if contact.get("is_rehearsal"):
        step = "Nobody picked up your phone. It rings once more by itself in about 5 minutes."
    else:
        name = contact["business_name"]
        step = f"Nobody picked up at {name}. It will be called once more by itself."
    return f"Nothing was ordered yet. {step}" if contact["order"] else step


def next_step(contact: dict) -> str | None:
    """What the person can do after a call. None while it is still going on."""
    if contact["status"] != "finished":
        return None
    name, quote, order = contact["business_name"], contact["quotes"], contact["order"]
    if contact.get("follow_up"):
        return after_follow_up(name, contact)
    if order and order.get("cancelled_at"):
        return "This order was cancelled. To buy something else, start a new request."
    if order:
        return after_order(name, contact, quote, order)
    demo = contact.get("is_rehearsal")
    match contact["outcome"]:
        case "declined" if demo:
            return "Whoever answered your phone did not want to talk. Ask for another demo call."
        case "wrong_number" if demo:
            return f"Whoever answered your phone did not play {name}. Ask for another demo call."
        case "voicemail" | "no_answer" if demo:
            return "Nobody picked up your phone. Ask for another demo call when you can answer."
        case "quoted" if expired(quote):
            return f"This quote expired. Have {name} called again for a new one."
        case "quoted":
            return after_quote(name, contact)
        case "follow_up":
            return (
                f"{name} has not said yes yet. Settle what it asked for, then have it called again."
            )
        case "unavailable":
            return "Ask another business, or change the date or the details."
        case "declined":
            return f"Do not have {name} called again. Phone it yourself, or ask another business."
        case "wrong_number":
            return f"The number listed for {name} is wrong. Ask another business."
        case "voicemail" | "no_answer":
            return (
                f"Nobody picked up at {name}. Try again later in the day, or ask another business."
            )
        case "cancelled":
            return "This call was stopped. Say what to change before anyone is called again."
        case _:
            return f"The call to {name} did not go through. Try it again, or ask another business."


def what_they_asked(name: str, contact: dict) -> str | None:
    """The steps the business gave the customer, in its order."""
    steps = (contact["quotes"] or {}).get("customer_steps")
    if not steps:
        return None
    numbered = " ".join(f"{n}. {step.rstrip('.')}." for n, step in enumerate(steps, start=1))
    if contact.get("is_rehearsal"):
        return f"This was a demo, so do not do this. On a real call, your steps: {numbered}"
    return f"{name} asked you to: {numbered}"


def after_quote(name: str, contact: dict) -> str:
    quote = contact["quotes"]
    if not quote:
        return f"{name} gave no single total. Decide the most you would pay to order it."
    instead = quote.get("offered_instead")
    offer = f"{name} offers {instead} instead of what you asked for." if instead else ""
    offer = f"{offer}{answered(contact)} ".lstrip()
    if quote["meets_deadline"] is False:
        return (
            f"{offer}{name} would not be ready in time. Accept the later time, or ask another "
            "business."
        )
    if quote["price"] is None:
        return f"{offer}{name} gave no single total. Decide the most you would pay to order it."
    price = dollars(quote["price"])
    if steps := what_they_asked(name, contact):
        return f"{offer}{steps} To have the agent tell them you want it first, order it at {price}."
    return f"{offer}If these terms work for you, order it at {price}."


def after_follow_up(name: str, contact: dict) -> str:
    asked, demo = contact["follow_up"], contact.get("is_rehearsal")
    ready = f" Ready: {asked['ready_by'].rstrip('.')}." if asked["ready_by"] else ""
    if steps := asked["customer_steps"]:
        ready += " " + what_they_asked(name, {**contact, "quotes": {"customer_steps": steps}})
    match contact["outcome"], asked["kind"]:
        case "settled", "cancel":
            return "The order is cancelled. To buy something else, start a new request." + ready
        case "settled" | "not_settled", _ if asked["has_order"] is False:
            return f"{name} does not have the order. You can order from the quote again."
        case "settled", "change":
            return f"The order is changed.{ready}"
        case "settled", _:
            return ready.strip() or f"{name} answered. Ask for another call if anything changes."
        case "not_settled", "check":
            return f"{name} could not say how the order is coming along. Check again later.{ready}"
        case "not_settled", _:
            return (
                f"The order stays as it was. If what {name} said is fine with you, say so and "
                "have it called again."
            )
        case "voicemail" | "no_answer", _:
            step = "Nobody picked up your phone." if demo else f"Nobody picked up at {name}."
        case "cancelled", _:
            step = "The call was stopped."
        case "wrong_number", _:
            step = "The call reached someone else."
        case "declined", _:
            step = f"{name} did not want to talk to an AI."
            if not demo:
                return f"{step} The order stays as it was. Phone it yourself."
        case _:
            step = "The call did not go through."
    return f"{step} The order stays as it was. Ask for the call again when you are ready."


def later_calls(order: dict, contacts: list[dict]) -> list[dict]:
    """The calls that settled something about an order after it was placed, oldest first."""
    if order["outcome"] != "ordered":
        return []
    return [
        contact
        for contact in contacts[contacts.index(order) + 1 :]
        if contact.get("follow_up")
        and contact["outcome"] == "settled"
        and contact["follow_up"]["has_order"] is not False
    ]


def ready_now(order: dict, contacts: list[dict]) -> str | None:
    """When an order is ready, by the last call that said so."""
    said = [call["follow_up"]["ready_by"] for call in later_calls(order, contacts)]
    first = (order["quotes"] or {}).get("ready_by")
    return next((ready for ready in reversed(said) if ready), first)


def is_changed(order: dict, contacts: list[dict]) -> bool:
    return any(call["follow_up"]["kind"] == "change" for call in later_calls(order, contacts))


def after_order(name: str, contact: dict, quote: dict | None, order: dict) -> str:
    outcome = contact["outcome"]
    demo = contact.get("is_rehearsal")
    match outcome:
        case "ordered" if demo:
            steps = what_they_asked(name, contact) or "Nothing real was ordered or has to be paid."
            return f"The demo order is placed. {steps}"
        case "unclear" if demo:
            return (
                "The call ended before the order was confirmed. Nothing real was ordered. Have the "
                "agent call again to check whether the shop has the order."
            )
        case "ordered" if steps := what_they_asked(name, contact):
            return f"The order is placed. {steps}"
        case "ordered":
            return f"The order is placed. Pay {name} directly, including any deposit."
        case "unclear":
            return (
                f"Have the agent call again to check whether {name} has the order. Nothing else "
                "can be ordered for this request until that is known."
            )
        case "changed" if expired(quote):
            step = f"The new terms expired. Have {name} called again for a new quote."
        case "changed":
            approved, price = order["approved_price"], quote and quote["price"]
            if price is not None and price != approved:
                change = (
                    f"The price is now {dollars(price)} instead of the {dollars(approved)} you "
                    "approved."
                )
            else:
                change = "The terms changed."
            step = f"{change} Approve the new terms, or choose another offer."
        case "unavailable":
            step = f"{name} can no longer do it. Choose another offer, or ask another business."
        case "declined" if demo:
            step = "Whoever answered did not take the order. Try the order again."
        case "voicemail" | "no_answer" if demo:
            step = "Nobody picked up your phone. Try the order again when you can answer."
        case "declined":
            step = f"{name} would not take the order. Phone it yourself, or choose another offer."
        case "wrong_number":
            step = "The call reached someone else. Choose another offer, or ask another business."
        case "voicemail" | "no_answer":
            step = f"Nobody picked up at {name}. Try the order again later in the day."
        case "cancelled":
            step = "The call was stopped. The quote can be ordered until it expires."
        case _:
            step = "The call did not go through. Try the order again."
    return f"Nothing was ordered. {step}"
