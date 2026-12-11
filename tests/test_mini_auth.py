"""Tests for Telegram Mini App HMAC verification (verify_init_data)."""

import hashlib
import hmac
import time
import urllib.parse
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from web.mini import INIT_DATA_TTL, verify_init_data

BOT_TOKEN = '0123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi'


def _make_init_data(tg_id=123456, extra=None, token=BOT_TOKEN, auth_date=None):
    """Build a valid Telegram Mini App initData string."""
    auth_date = str(int(time.time()) if auth_date is None else auth_date)
    user = '{"id":' + str(tg_id) + ',"first_name":"Тест + A & B"}'
    pairs = {'auth_date': auth_date, 'query_id': 'fixture = +', 'user': user}
    if extra:
        pairs.update(extra)
    check_string = '\n'.join(f'{k}={pairs[k]}' for k in sorted(pairs))
    secret = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    pairs['hash'] = h
    return urllib.parse.urlencode(pairs)


@patch('web.mini.config')
def test_valid_init_data(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    init_data = _make_init_data(tg_id=9999)
    result = verify_init_data(init_data)
    assert result == 9999


@patch('web.mini.config')
def test_tampered_data(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    init_data = _make_init_data(tg_id=12345)
    # Tamper with the user value after the HMAC was computed
    tampered = init_data.replace('12345', '99999')
    with pytest.raises(HTTPException) as exc_info:
        verify_init_data(tampered)
    assert exc_info.value.status_code == 403


@patch('web.mini.config')
def test_future_timestamp(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    # A far-future auth_date must be refused (the old check only saw the past
    # TTL, so a validly-signed future date would otherwise pass forever).
    future = int(time.time()) + 3600
    init_data = _make_init_data(tg_id=12345, auth_date=future)
    with pytest.raises(HTTPException) as exc_info:
        verify_init_data(init_data)
    assert exc_info.value.status_code == 403


@patch('web.mini.config')
def test_expired_timestamp(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    init_data = _make_init_data(auth_date=int(time.time()) - INIT_DATA_TTL - 1)
    with pytest.raises(HTTPException) as exc_info:
        verify_init_data(init_data)
    assert exc_info.value.status_code == 403


@patch('web.mini.config')
def test_missing_fields_empty(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    with pytest.raises(HTTPException) as exc_info:
        verify_init_data('')
    assert exc_info.value.status_code == 403


@patch('web.mini.config')
def test_missing_fields_partial(mock_config):
    mock_config.BOT_TOKEN = BOT_TOKEN
    valid = _make_init_data()
    for payload in (
        'key=val', '&'.join(('auth_date=0', valid)), valid + '&%68ash=x',
        'malformed&hash=x', 'user=%FF&hash=x', 'user=x&hash=%C3%A9',
    ):
        with pytest.raises(HTTPException) as exc_info:
            verify_init_data(payload)
        assert exc_info.value.status_code == 403


@patch('web.mini.config')
def test_bad_bot_token(mock_config):
    mock_config.BOT_TOKEN = 'wrong:token'
    init_data = _make_init_data(tg_id=12345)
    with pytest.raises(HTTPException) as exc_info:
        verify_init_data(init_data)
    assert exc_info.value.status_code == 403
