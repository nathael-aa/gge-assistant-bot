import asyncio
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager

import pytest

import discord_bot

SECRET = "test-secret"
BODY = '{"type": "upvote", "user": "123"}'


class _Request:
    def __init__(self, headers, body=BODY):
        self.headers = headers
        self._body = body

    async def text(self):
        return self._body


def _signed_headers(ts, body=BODY, secret=SECRET):
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
    return {"x-topgg-signature": f"t={ts},v1={sig}"}


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setenv("TOPGG_WEBHOOK_SECRET", SECRET)
    return discord_bot.GGEAssistantBot()


def _status(bot, request):
    return asyncio.run(bot.vote_handler(request)).status


def test_refuses_every_request_when_the_secret_is_missing(bot, monkeypatch):
    monkeypatch.delenv("TOPGG_WEBHOOK_SECRET")

    assert _status(bot, _Request(_signed_headers(int(time.time())))) == 503


def test_refuses_an_unsigned_request(bot):
    assert _status(bot, _Request({})) == 401


def test_refuses_a_signature_made_with_another_secret(bot):
    now = int(time.time())

    assert _status(bot, _Request(_signed_headers(now, secret="attacker"))) == 401


def test_refuses_a_correctly_signed_request_older_than_five_minutes(bot):
    old = int(time.time()) - 600

    assert _status(bot, _Request(_signed_headers(old))) == 401


def test_refuses_a_tampered_body(bot):
    now = int(time.time())

    assert _status(bot, _Request(_signed_headers(now), body=BODY.replace("123", "999"))) == 401


def test_a_valid_vote_is_recorded_once_and_its_resend_is_acknowledged(bot, monkeypatch, tmp_path):
    monkeypatch.setattr(discord_bot, "JOUEURS_DIR", tmp_path)
    monkeypatch.delenv("WEBHOOK_VOTES", raising=False)

    async def no_user(_user_id):
        return None  # no Discord connection in tests: the thank-you DM is skipped

    monkeypatch.setattr(bot, "fetch_user", no_user)
    headers = _signed_headers(int(time.time()))
    writes = []
    real_transaction = discord_bot.json_transaction
    monkeypatch.setattr(discord_bot, "json_transaction", lambda *a, **k: writes.append(1) or real_transaction(*a, **k))

    assert _status(bot, _Request(headers)) == 200
    # top.gg resends a request it timed out on: acknowledged (200, so it stops retrying) without a second write.
    assert _status(bot, _Request(headers)) == 200
    assert len(writes) == 1

    votes = json.loads((tmp_path / "votes.json").read_text(encoding="utf-8"))
    assert list(votes) == ["123"]


def test_a_vote_that_cannot_be_saved_is_refused_and_the_same_request_is_accepted_on_retry(bot, monkeypatch, tmp_path):
    monkeypatch.setattr(discord_bot, "JOUEURS_DIR", tmp_path)
    monkeypatch.delenv("WEBHOOK_VOTES", raising=False)
    monkeypatch.delenv("WEBHOOK_SYSTEM", raising=False)  # a failed save also sends a crash alert: keep it off the network

    async def no_user(_user_id):
        return None

    monkeypatch.setattr(bot, "fetch_user", no_user)
    real_transaction = discord_bot.json_transaction

    @asynccontextmanager
    async def disk_full(*_args, **_kwargs):
        raise OSError("disk full")
        yield  # pragma: no cover

    headers = _signed_headers(int(time.time()))

    monkeypatch.setattr(discord_bot, "json_transaction", disk_full)
    assert _status(bot, _Request(headers)) == 503  # not 200: top.gg only retries a vote it was refused
    assert not (tmp_path / "votes.json").exists()

    monkeypatch.setattr(discord_bot, "json_transaction", real_transaction)
    assert _status(bot, _Request(headers)) == 200  # same signed request, now that the write works
    votes = json.loads((tmp_path / "votes.json").read_text(encoding="utf-8"))
    assert list(votes) == ["123"]
