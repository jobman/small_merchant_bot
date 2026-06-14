from booking_bot.config import Settings


def test_owner_ids_accept_comma_separated_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("OWNER_IDS", "123, 456")

    settings = Settings(_env_file=None)

    assert settings.owner_ids == frozenset({123, 456})
