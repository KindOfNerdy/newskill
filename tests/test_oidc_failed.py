"""A login that fails at or after the provider ends with a message, not with an error page."""
import pytest

MESSAGE = "Die Anmeldung hat nicht geklappt"


@pytest.mark.parametrize("answer", ["code=x&state=unknown", "error=access_denied&state=unknown", ""])
def test_message_on_the_start_page(client, answer):
    r = client.get(f"/auth/callback?{answer}")
    assert (r.status_code, r.location) == (302, "/")      # not /auth/login, that leads straight back to the provider
    assert MESSAGE in client.get("/").text


def test_message_on_the_login_page_with_local_accounts(app_module, client, db):
    db.set_setting("login_local", "1")
    db.db.session.commit()
    assert client.get("/auth/callback?code=x&state=unknown").location == "/auth/login"
    assert MESSAGE in client.get("/auth/login").text


def test_reloaded_callback_keeps_the_session(login):
    client = login("kim")
    assert client.get("/auth/callback?code=x&state=used").location == "/dashboard"
    r = client.get("/dashboard")
    assert r.status_code == 200 and MESSAGE not in r.text
