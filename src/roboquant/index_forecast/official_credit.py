"""Fetch current, dated KOFIA FreeSIS margin lending observations without credentials."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.request import Request, urlopen

KST = timezone(timedelta(hours=9), "KST")
SOURCE = "kofia_freesis_margin_credit"
MARKETS = ("GLOBAL", "KOSPI", "KOSDAQ")
MILLION = 1_000_000
PERIOD_DAYS = 31
PERIOD_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
STOCK_SUMMARY_URL = "https://freesis.kofia.or.kr/stockSubMain/STATSCUSUBMAIN01BO.do"
FREESIS_URL = "https://freesis.kofia.or.kr/stat/main.do"
FSC_URL = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/getGrantingOfCreditBalanceInfo"
TIMEOUT_SECONDS = 7
MAX_BYTES = 1_000_000


class CreditSourceError(RuntimeError):
    """The official snapshot is missing, ambiguous, stale or malformed."""


def _now_utc() -> datetime:
    return datetime.now(UTC)


class _SummaryParser(HTMLParser):
    """Recognize the one labeled FreeSIS summary card, not other money fields."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.current = None
        self.capture = None
        self.text = []
        self.matches = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "dl":
            if self.depth == 0:
                self.current = {"labels": [], "fields": {}}
            self.depth += 1
        elif (
            self.depth
            and tag == "a"
            and re.search(r"clickJisuMenu\(\s*['\"]OS0026['\"]\s*\)", attrs.get("onclick", ""))
        ):
            self.capture, self.text = "label", []
        elif self.depth and tag == "span":
            names = set(attrs.get("class", "").split()) & {"dan", "date", "num1"}
            if len(names) == 1:
                self.capture, self.text = names.pop(), []

    def handle_data(self, data):
        if self.capture:
            self.text.append(data)

    def handle_endtag(self, tag):
        if (
            self.depth
            and self.capture
            and (
                (tag == "a" and self.capture == "label")
                or (tag == "span" and self.capture != "label")
            )
        ):
            value = "".join(self.text).strip()
            if self.capture == "label":
                self.current["labels"].append(value)
            else:
                self.current["fields"].setdefault(self.capture, []).append(value)
            self.capture, self.text = None, []
        if tag == "dl" and self.depth:
            self.depth -= 1
            if not self.depth and self.current["labels"]:
                self.matches.append(self.current)
                self.current = None


def _read(url: str, payload: dict | None = None) -> tuple[bytes, datetime]:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "roboquant-credit-research/1.0",
            "Accept": "text/html, application/json",
        },
    )
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        content = response.read(MAX_BYTES + 1)
    received = _now_utc()
    if len(content) > MAX_BYTES:
        raise CreditSourceError("Official response exceeds size limit")
    return content, received


def _summary(content: bytes, *, as_of: datetime, received: datetime) -> dict:
    try:
        parser = _SummaryParser()
        parser.feed(content.decode("utf-8", errors="strict"))
        if len(parser.matches) != 1:
            raise ValueError
        card = parser.matches[0]
        fields = card["fields"]
        if card["labels"] != ["신용융자"] or set(fields) != {"dan", "date", "num1"}:
            raise ValueError
        if any(len(fields[key]) != 1 for key in fields) or fields["dan"][0] != "백만원":
            raise ValueError
        amount, date_text = fields["num1"][0], fields["date"][0]
        if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)", amount):
            raise ValueError
        if not re.fullmatch(r"\d{2}/\d{2}", date_text):
            raise ValueError
        local_now = received.astimezone(KST).date()
        local_asof = as_of.astimezone(KST).date()
        if local_now != local_asof:
            raise ValueError
        month, day = map(int, date_text.split("/"))
        observation = date(local_asof.year, month, day)
        if observation > local_asof:
            observation = date(local_asof.year - 1, month, day)
        if local_asof - observation > timedelta(days=10):
            raise ValueError
        value = int(amount.replace(",", "")) * 1_000_000
        if value <= 0:
            raise ValueError
    except (ValueError, UnicodeError, KeyError, TypeError, OverflowError) as exc:
        raise CreditSourceError(
            "FreeSIS summary lacks a unique, current, valid KRW-million credit observation"
        ) from exc
    return _row("GLOBAL", observation, value, "kofia_freesis_margin_credit", received)


def _row(market: str, observation: date, value: int, source: str, received: datetime) -> dict:
    return {
        "market": market,
        "series": "MARGIN_CREDIT_BALANCE",
        "observation_date": observation.isoformat(),
        "value": value,
        "unit": "KRW",
        "source": source,
        "received_at": received.astimezone(UTC).isoformat(),
        "published_at": None,
        "is_final": None,
        "availability_policy": "observed",
    }


def _nonnegative_integer(value) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= 2**53 or number != number.to_integral_value():
            raise ValueError
        return int(number)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError from exc


def _period_day(raw: str) -> date:
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{8}", raw):
        raise ValueError("Invalid FreeSIS date")
    return datetime.strptime(raw, "%Y%m%d").date()


def validate_credit_rows(rows: list[dict], *, as_of: datetime) -> list[dict]:
    """Validate one network receipt, including an observation array exchanged by hosted jobs."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    current = as_of.astimezone(KST).date()
    if not isinstance(rows, list) or not 1 <= len(rows) <= 3 * PERIOD_DAYS:
        raise CreditSourceError("Empty or oversized FreeSIS receipt")
    days = {}
    stamps = set()
    try:
        for row in rows:
            day = date.fromisoformat(row["observation_date"])
            received = datetime.fromisoformat(row["received_at"])
            market, amount = row["market"], row["value"]
            if (day.isoformat() != row["observation_date"]
                    or not current - timedelta(days=PERIOD_DAYS - 1) <= day <= current
                    or received.utcoffset() is None or received > as_of
                    or received.astimezone(KST).date() != current
                    or row["source"] != SOURCE or row["unit"] != "KRW"
                    or row["series"] != "MARGIN_CREDIT_BALANCE" or row["availability_policy"] != "observed"
                    or row["published_at"] is not None or row["is_final"] is not None
                    or market not in MARKETS or type(amount) is not int
                    or not 0 < amount <= 2**53 or amount % MILLION):
                raise ValueError
            values = days.setdefault(day, {})
            if market in values:
                raise ValueError
            values[market] = amount
            stamps.add(received)
        # One snapshot is either the period table or a nationwide summary.
        scope = set(next(iter(days.values())))
        if (len(stamps) != 1 or scope not in ({"GLOBAL"}, set(MARKETS))
                or max(days) < current - timedelta(days=10)):
            raise ValueError
        for values in days.values():
            if set(values) != scope:
                raise ValueError
            if len(scope) == 3 and abs(values["GLOBAL"] - values["KOSPI"] - values["KOSDAQ"]) > MILLION:
                raise ValueError
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError) as exc:
        raise CreditSourceError("Invalid FreeSIS receipt date, unit, scope or market sum") from exc
    return rows


def collect_credit_period(*, as_of: datetime) -> list[dict]:
    """Read the same dated daily table as the FreeSIS settlement-date spreadsheet."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    end = as_of.astimezone(KST).date()
    start = end - timedelta(days=PERIOD_DAYS - 1)
    payload = {"dmSearch": {
        "OBJ_NM": "STATSCU0100000070BO", "tmpV1": "D", "tmpV40": str(MILLION), "tmpV41": "1",
        "tmpV45": start.strftime("%Y%m%d"), "tmpV46": end.strftime("%Y%m%d"),
    }}
    try:
        raw, received = _read(PERIOD_URL, payload)
        table = json.loads(raw)
        # This table returns a blank unit label. tmpV40 selects the divisor in won.
        if table["unit"] not in ("", "백만원") or not isinstance(table["ds1"], list):
            raise ValueError("Unexpected FreeSIS table unit or shape")
        rows = []
        for entry in table["ds1"]:
            day = _period_day(entry["TMPV1"])
            for market, column in zip(MARKETS, ("TMPV2", "TMPV3", "TMPV4"), strict=True):
                amount = _nonnegative_integer(entry[column])
                rows.append(_row(market, day, amount * MILLION, SOURCE, received))
        if received.astimezone(KST).date() != end:
            raise ValueError("FreeSIS request crossed the collection day")
        return validate_credit_rows(rows, as_of=received)
    except (OSError, ValueError, TypeError, LookupError, OverflowError) as exc:
        raise CreditSourceError("FreeSIS daily margin lending table unavailable or invalid") from exc


def _stock_summary(as_of: datetime) -> list[dict]:
    raw, received = _read(STOCK_SUMMARY_URL, {
        "userId": "GUEST", "serviceId": "STATSCUSUBMAIN01", "tmpV87": "1",
    })
    table = json.loads(raw)
    if table["success"] is not True or table["code"] != "SUCCESS" or received.astimezone(KST).date() != as_of.astimezone(KST).date():
        raise ValueError("Unexpected FreeSIS stock summary")
    credit, = (r for r in table["dsResultList"] if (r["TMPV1"], r["TMPV2"]) == ("신용공여", "신용거래융자"))
    rows = []
    for i in range(6, 21):
        column = f"TMPV{i}"
        day = _period_day(table["dmTitle"][column])
        amount = _nonnegative_integer(credit[column]) * MILLION
        rows.append(_row("GLOBAL", day, amount, SOURCE, received))
    return validate_credit_rows(rows, as_of=received)


def collect_credit_balances(*, as_of: datetime, api_key: str | None = None) -> list[dict]:
    """Try the period table, the dated market summary, then the labeled homepage card.

    The optional api_key keyword is retained for compatibility. All three routes are public.
    """
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    try:
        return collect_credit_period(as_of=as_of)
    except CreditSourceError:
        pass
    try:
        return _stock_summary(as_of)
    except (CreditSourceError, OSError, ValueError, TypeError, LookupError, OverflowError):
        pass
    try:
        raw, received = _read(FREESIS_URL)
        return validate_credit_rows([_summary(raw, as_of=as_of, received=received)], as_of=received)
    except (OSError, ValueError, TypeError, LookupError) as exc:
        raise CreditSourceError("FreeSIS margin lending summary unavailable or invalid") from exc
