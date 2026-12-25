#  Project:      dfe-engine
#  File:         tests/unit/test_clickhouse/test_errors.py
#  Purpose:      ClickHouse error taxonomy - classify + retry-decision classifiers
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for the CH error taxonomy - pure logic, no CH connection.

These classifiers are the SSoT the CH manager injects into scalo's
:class:`~scalo.resilience.ReconnectingResilience` as ``is_transient`` /
``is_reconnectable``: they decide connection-outage (reconnect) vs rate-limit
(back off, no reconnect) vs real query error (surface immediately).
"""

from __future__ import annotations

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from dfe_engine.clickhouse.errors import (
    ChError,
    ErrorCategory,
    caller_message,
    classify,
    is_connection_error,
    is_identity_error,
    is_retryable_error,
    parse_code,
    server_message,
    unknown_identifier,
    wrap_ch_error,
)


def _exc(code: int, tail: str = "message") -> Exception:
    """A driver-style error string carrying a CH ``Code: NNN`` (what the driver emits)."""
    return Exception(f"Code: {code}. DB::Exception: {tail}")


_SERVER_TEXT = "Code: 47. DB::Exception: Unknown identifier `x`. (UNKNOWN_IDENTIFIER)"


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        pytest.param(
            "Received ClickHouse exception, code: 47, server response: "
            f"{_SERVER_TEXT} (for url http://127.0.0.1:20022)",
            _SERVER_TEXT,
            id="driver-wrapped",
        ),
        pytest.param(
            f"{_SERVER_TEXT} (for url https://ch.internal:8443)", _SERVER_TEXT, id="url-only"
        ),
        pytest.param(_SERVER_TEXT, _SERVER_TEXT, id="bare"),
        pytest.param("  ", "", id="empty"),
    ],
)
def test_the_server_message_carries_no_driver_wrapper_or_url(raw, shown):
    assert server_message(Exception(raw)) == shown


def _served(code: int, tail: str, name: str | None = None) -> DatabaseError:
    """The driver's error for a server's text, *name* being what it read from all of it."""
    text = f"Received ClickHouse exception, server response: Code: {code}. {tail}"
    return DatabaseError(text, code=code, name=name)


_STOPPED = "ClickHouse stopped with {} on a value it read from a row or was given{}; the engine log has the reason"
_OR_NULL = ", and the function's ...OrNull form reads such a value as NULL"


@pytest.mark.parametrize(
    ("exc", "told"),
    [
        *(
            pytest.param(
                _served(code, f"DB::Exception: Named. ({name}) (for url http://ch:8123)"),
                f"Code: {code}. DB::Exception: Named. ({name})",
                id=name,
            )
            for code, name in (
                (46, "UNKNOWN_FUNCTION"),
                (47, "UNKNOWN_IDENTIFIER"),
                (60, "UNKNOWN_TABLE"),
                (81, "UNKNOWN_DATABASE"),
                (158, "TOO_MANY_ROWS"),
                (159, "TIMEOUT_EXCEEDED"),
                (201, "QUOTA_EXCEEDED"),
                (241, "MEMORY_LIMIT_EXCEEDED"),
                (497, "ACCESS_DENIED"),
            )
        ),
        *(
            pytest.param(
                _served(
                    158, f"DB::Exception: Limit exceeded, max rows: 5.00{said}. (TOO_MANY_ROWS)"
                ),
                "Code: 158. DB::Exception: Limit exceeded, max rows: 5.00. (TOO_MANY_ROWS)",
                id=f"no-count-of-what-was-read{said}",
            )
            for said in (
                ", current rows: 7.00",
                ", current rows: 204.80 thousand",
                ", current bytes: 1.50 MiB",
            )
        ),
        pytest.param(
            _served(160, "DB::Exception: Estimated rows to process: 7 (3 read). (TOO_SLOW)"),
            "ClickHouse stopped with TOO_SLOW (code 160); the engine log has the reason",
            id="TOO_SLOW",
        ),
        *(
            pytest.param(
                _served(code, f"DB::Exception: 'held (BACK)' ({name}) (version 26.8 (official))"),
                _STOPPED.format(f"{name} (code {code})", hint),
                id=name,
            )
            for code, name, hint in (
                (6, "CANNOT_PARSE_TEXT", _OR_NULL),
                (36, "BAD_ARGUMENTS", ""),
                (41, "CANNOT_PARSE_DATETIME", _OR_NULL),
                (42, "NUMBER_OF_ARGUMENTS_DOESNT_MATCH", ""),
                (43, "ILLEGAL_TYPE_OF_ARGUMENT", ""),
                (53, "TYPE_MISMATCH", ""),
                (62, "SYNTAX_ERROR", ""),
                (72, "CANNOT_PARSE_NUMBER", _OR_NULL),
            )
        ),
        pytest.param(
            _served(252, "DB::Exception: 'held back' (TOO_MANY_PARTS)", "TOO_MANY_PARTS"),
            "ClickHouse stopped with TOO_MANY_PARTS (code 252); the engine log has the reason",
            id="a-code-the-engine-does-not-list",
        ),
        pytest.param(
            _served(60, "DB::Exception: x: Code: 36. DB::Exception: 'held back' (BAD_ARGUMENTS)"),
            "ClickHouse stopped with UNKNOWN_TABLE (code 60); the engine log has the reason",
            id="another-servers-error-inside",
        ),
        pytest.param(
            _served(
                252, "DB::Exception: x: Code: 36. DB::Exception: y (BAD_ARGUMENTS)", "BAD_ARGUMENTS"
            ),
            "ClickHouse stopped with code 252; the engine log has the reason",
            id="another-servers-error-inside-a-code-the-engine-does-not-list",
        ),
        pytest.param(
            _served(6, "DB::Exception: some text (PLACEHOLDER) (for url http://ch:8123)"),
            _STOPPED.format("CANNOT_PARSE_TEXT (code 6)", _OR_NULL),
            id="a-bracketed-word-ends-a-cut-text",
        ),
        pytest.param(
            _served(252, "DB::Exception: some text (PLACEHOLDER) (for url http://ch:8123)"),
            "ClickHouse stopped with code 252; the engine log has the reason",
            id="a-bracketed-word-and-no-name-from-the-driver",
        ),
        pytest.param(
            _served(252, "DB::Exception: some text (for url http://ch:8123)", "TOO_MANY_PARTS"),
            "ClickHouse stopped with TOO_MANY_PARTS (code 252); the engine log has the reason",
            id="a-cut-text-the-driver-named",
        ),
        pytest.param(
            DatabaseError("'held back'"),
            "ClickHouse failed without an error code; the engine log has the reason",
            id="a-driver-error-with-no-code",
        ),
        pytest.param(
            _served(210, "DB::NetException: http://ch.internal (NETWORK_ERROR)"),
            "ClickHouse could not be reached",
            id="connection",
        ),
        pytest.param(ValueError("no customers"), "no customers", id="the-engines-own"),
    ],
)
def test_a_caller_is_told_clickhouses_text_only_for_a_code_that_quotes_no_row(exc, told):
    assert caller_message(exc) == told


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        pytest.param(
            "Received ClickHouse exception, code: 47, server response: Code: 47. DB::Exception: "
            "Unknown expression or function identifier `test` in scope SELECT * FROM dfe.t "
            "WHERE (test = 'test'). (UNKNOWN_IDENTIFIER) (for url http://127.0.0.1:8123)",
            "test",
            id="analyzer-wrapped",
        ),
        pytest.param(
            "Code: 47. DB::Exception: Unknown expression identifier `host.name` in scope "
            "SELECT 1. (UNKNOWN_IDENTIFIER)",
            "host.name",
            id="expression-identifier-dotted",
        ),
        pytest.param(
            "Code: 47. DB::Exception: Missing columns: 'test' while processing query: "
            "'SELECT 1', required columns: 'test'. (UNKNOWN_IDENTIFIER)",
            "test",
            id="older-planner",
        ),
        pytest.param(_SERVER_TEXT, "x", id="colon-free-unknown-identifier"),
        pytest.param(
            "Code: 47. DB::Exception: something unquoted. (UNKNOWN_IDENTIFIER)",
            None,
            id="no-quoted-name",
        ),
        pytest.param(
            "Code: 60. DB::Exception: Unknown identifier `test`. (UNKNOWN_TABLE)",
            None,
            id="another-code",
        ),
        pytest.param("Connection refused", None, id="no-code"),
    ],
)
def test_the_unknown_identifier_is_the_name_clickhouse_quotes(raw, name):
    assert unknown_identifier(Exception(raw)) == name


class TestParseCode:
    def test_parses_code(self):
        assert parse_code(_exc(60, "Unknown table")) == 60

    def test_none_when_absent(self):
        assert parse_code(Exception("no code here")) is None


class TestClassify:
    def test_connection_codes(self):
        assert classify(_exc(209)) is ErrorCategory.CONNECTION  # SOCKET_TIMEOUT
        assert classify(_exc(210)) is ErrorCategory.CONNECTION  # NETWORK_ERROR

    def test_rate_limited_code(self):
        assert classify(_exc(202)) is ErrorCategory.RATE_LIMITED  # TOO_MANY_SIMULTANEOUS_QUERIES

    def test_query_logic_codes(self):
        assert classify(_exc(62)) is ErrorCategory.USER_ERROR  # SYNTAX_ERROR
        assert classify(_exc(60)) is ErrorCategory.NOT_FOUND  # UNKNOWN_TABLE
        assert classify(_exc(241)) is ErrorCategory.RESOURCE_LIMIT  # MEMORY_LIMIT_EXCEEDED
        assert classify(_exc(201)) is ErrorCategory.RESOURCE_LIMIT  # QUOTA_EXCEEDED
        assert classify(_exc(159)) is ErrorCategory.TIMEOUT  # TIMEOUT_EXCEEDED

    def test_python_builtin_connection_errors(self):
        assert classify(ConnectionError("connection refused")) is ErrorCategory.CONNECTION
        assert classify(TimeoutError("timed out")) is ErrorCategory.CONNECTION

    def test_raw_transport_text_without_code(self):
        # A urllib3 / OS socket error carries no "Code: NNN" - match the keywords.
        assert classify(Exception("Connection refused")) is ErrorCategory.CONNECTION
        assert classify(Exception("Max retries exceeded")) is ErrorCategory.CONNECTION

    def test_unknown_without_code_or_keyword(self):
        assert classify(Exception("something odd happened")) is ErrorCategory.UNKNOWN

    def test_unmapped_code_is_server(self):
        assert classify(_exc(999999)) is ErrorCategory.SERVER


class TestIsRetryableError:
    def test_connection_is_retryable(self):
        assert is_retryable_error(_exc(210)) is True

    def test_rate_limit_is_retryable(self):
        assert is_retryable_error(_exc(202)) is True

    def test_syntax_not_retryable(self):
        assert is_retryable_error(_exc(62)) is False

    def test_memory_limit_not_retryable(self):
        assert is_retryable_error(_exc(241)) is False
        assert is_retryable_error(_exc(201)) is False

    def test_exec_timeout_not_retryable(self):
        # 159 TIMEOUT_EXCEEDED is a query-exec timeout, NOT a transport timeout.
        assert is_retryable_error(_exc(159)) is False


class TestIsConnectionError:
    def test_connection_true(self):
        assert is_connection_error(_exc(209)) is True

    def test_rate_limit_is_not_a_connection_error(self):
        # RATE_LIMITED is retryable but must NOT reconnect (the connection is fine).
        assert is_connection_error(_exc(202)) is False

    def test_query_error_is_not_a_connection_error(self):
        assert is_connection_error(_exc(62)) is False


class TestIsIdentityError:
    def test_a_refused_login_is_an_identity_error(self):
        assert (
            is_identity_error(_exc(516, "Authentication failed")) is True
        )  # AUTHENTICATION_FAILED
        assert is_identity_error(_exc(192, "There is no user")) is True  # UNKNOWN_USER
        assert is_identity_error(_exc(193, "Wrong password")) is True  # WRONG_PASSWORD

    def test_a_missing_grant_is_not(self):
        """The user exists and is known. It lacks a privilege, which waiting does not fix."""
        assert is_identity_error(_exc(497, "Not enough privileges")) is False

    def test_an_outage_is_not(self):
        assert is_identity_error(ConnectionRefusedError("Connection refused")) is False

    def test_a_refused_login_is_outside_the_resilience_retry_set(self):
        assert is_retryable_error(_exc(516)) is False


class TestWrapChError:
    def test_wrap_carries_code_and_category(self):
        wrapped = wrap_ch_error(_exc(60, "Unknown table 'x'"))
        assert isinstance(wrapped, ChError)
        assert wrapped.code == 60
        assert wrapped.category is ErrorCategory.NOT_FOUND
        assert wrapped.user_safe is True

    def test_wrap_is_idempotent(self):
        original = wrap_ch_error(_exc(62))
        assert wrap_ch_error(original) is original

    def test_server_error_not_user_safe(self):
        wrapped = wrap_ch_error(Exception("Connection refused"))
        assert wrapped.category is ErrorCategory.CONNECTION
        assert wrapped.user_safe is False
