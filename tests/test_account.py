"""The pages people see, and what deleting an account leaves behind."""

import os
import secrets
from uuid import uuid4

import httpx
import pytest

SUPABASE = os.environ["SUPABASE_URL"]
KEY = {"apikey": os.environ["SUPABASE_PUBLISHABLE_KEY"]}


@pytest.fixture
def person():
    """Someone who just typed their password: their id and how they are signed in."""
    login = {"email": f"{secrets.token_hex(8)}@example.com", "password": secrets.token_hex(8)}
    httpx.post(f"{SUPABASE}/auth/v1/signup", headers=KEY, json=login).raise_for_status()
    account = httpx.post(
        f"{SUPABASE}/auth/v1/token?grant_type=password", headers=KEY, json=login
    ).json()
    return account["user"]["id"], {"Authorization": f"Bearer {account['access_token']}"}


@pytest.fixture
def ask(db):
    """Record a request with one call, as if the agent had made it. Returns the contact id."""

    def run(user_id: str, status: str) -> str:
        request, contact = str(uuid4()), str(uuid4())
        db.execute(
            "insert into requests (id, user_id, caller_name, item, details, needed_by)"
            " values (%s, %s, 'Dana', 'Birthday cake', 'Says Happy 40th Dana', 'Friday')",
            (request, user_id),
        )
        db.execute(
            "insert into contacts (id, request_id, business_name, to_number, is_rehearsal, status,"
            " outcome, summary, twilio_sid)"
            " values (%s, %s, 'Bakery', '+16025550123', true, %s, %s, 'Dana pays $40', %s)",
            (contact, request, status, "quoted" if status == "finished" else None, contact),
        )
        db.execute(
            "insert into messages (contact_id, speaker, body) values (%s, 'agent', 'For Dana')",
            (contact,),
        )
        db.execute("insert into quotes (contact_id, price) values (%s, 40)", (contact,))
        db.execute(
            "insert into orders (contact_id, quote_id, approved_price, customer_phone)"
            " values (%s, %s, 40, '+16025550100')",
            (contact, contact),
        )
        return contact

    yield run
    db.execute("delete from contacts where to_number = '+16025550123'")


def test_deleting_an_account_erases_the_person_but_not_the_call_count(server, db, person, ask):
    user_id, signed_in = person
    contact = ask(user_id, "finished")

    assert httpx.post(f"{server}/account/delete", headers=signed_in).status_code == 204

    assert not db.execute("select 1 from auth.users where id = %s", (user_id,)).fetchone()
    # The daily limits count contacts, so this one has to stay.
    kept = db.execute(
        "select c.status, c.outcome, c.summary, c.twilio_sid,"
        " r.user_id, r.caller_name, r.item, r.details, r.needed_by"
        " from contacts c join requests r on r.id = c.request_id where c.id = %s",
        (contact,),
    ).fetchone()
    assert kept == ("finished", "quoted", None, None, None, "", "Deleted", None, None)
    for table in ("messages", "quotes", "orders"):
        left = db.execute(f"select 1 from {table} where contact_id = %s", (contact,)).fetchone()
        assert left is None, table


def test_an_account_is_not_deleted_during_a_call(server, db, person, ask):
    user_id, signed_in = person
    ask(user_id, "active")
    response = httpx.post(f"{server}/account/delete", headers=signed_in)
    assert response.status_code == 409
    assert "still going" in response.json()["detail"]
    assert db.execute("select 1 from auth.users where id = %s", (user_id,)).fetchone()


def test_claude_cannot_delete_an_account(server, connect):
    response = httpx.post(
        f"{server}/account/delete", headers={"Authorization": f"Bearer {connect()}"}
    )
    assert response.status_code == 403


def test_an_old_sign_in_cannot_delete_an_account(server, person, monkeypatch):
    monkeypatch.setattr("offline_commerce.account.FRESH_SECONDS", -1)
    assert httpx.post(f"{server}/account/delete", headers=person[1]).status_code == 403


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nonsense"}])
def test_deleting_needs_a_sign_in(server, headers):
    assert httpx.post(f"{server}/account/delete", headers=headers).status_code == 401


@pytest.mark.parametrize("path", ["/", "/account", "/privacy"])
def test_pages_are_complete(server, path):
    page = httpx.get(server + path)
    assert page.status_code == 200
    assert "{{" not in page.text


def test_the_homepage_says_when_calls_are_rehearsals(server):
    assert "every call goes to our own test phone" in httpx.get(server).text.replace("\n", " ")
