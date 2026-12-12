"""Minimal read-only Azure Resource Manager / Azure Monitor client (bearer token from the Azure CLI)."""

import json
import logging
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol, TypedDict

ARM = "https://management.azure.com"
METRICS_API = "2023-10-01"
URL_SAFE = ":/?#[]@!$&'()*+,;=%~-._"

log = logging.getLogger(__name__)


class AzureError(Exception):
    pass


def encode_next_link(url: str) -> str:
    """Make a server-supplied paging link safe for `urllib`.

    Azure returns `nextLink` values whose opaque `$skiptoken` can hold raw spaces (and other characters
    `http.client` refuses with `InvalidURL`). Everything outside the URL's reserved/unreserved set is
    percent-encoded; existing `%XX` escapes and the link's structure are left untouched.
    """
    return urllib.parse.quote(url, safe=URL_SAFE)


class Transport(Protocol):
    def __call__(self, method: str, url: str, body: dict[str, object] | None) -> dict[str, object] | None:
        """Return the JSON response, or None for 404."""
        ...


def az_access_token() -> str:
    try:
        proc = subprocess.run(
            ["az", "account", "get-access-token", "--resource", ARM, "--query", "accessToken", "-o", "tsv"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AzureError("Azure CLI (`az`) not found; install it and run `az login`") from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AzureError("could not get an Azure token; run `az login` first:\n" + proc.stderr.strip()[:300])
    return proc.stdout.strip()


def az_current_subscription() -> str:
    proc = subprocess.run(
        ["az", "account", "show", "--query", "id", "-o", "tsv"], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise AzureError("no current Azure subscription; run `az login` or pass --subscription-id")
    return proc.stdout.strip()


def http_transport(
    token_provider: Callable[[], str] = az_access_token, throttle_waits: Sequence[float] | None = None
) -> Transport:
    """Transport over urllib with the Azure CLI's bearer token.

    By default a 429 is retried like any other transient error (short exponential backoff). With `throttle_waits`
    a 429 is instead retried after exactly those waits (seconds, at least the server's Retry-After) and the call
    fails once they are used up; for APIs with a per-minute quota such as Cost Management queries.
    """
    token = token_provider()

    def call(method: str, url: str, body: dict[str, object] | None) -> dict[str, object] | None:
        data = json.dumps(body).encode() if body is not None else None
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "bicep-cost/0.1",
        }
        last: Exception | None = None
        throttled = 0
        for attempt in range(6):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=90) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None
                last = exc
                if exc.code not in (429, 500, 502, 503, 504):
                    detail = exc.read().decode(errors="replace")[:300]
                    raise AzureError(f"{method} {url.split('?')[0]} -> HTTP {exc.code}: {detail}") from exc
                retry_after = exc.headers.get("Retry-After")
                retry_after_s = float(retry_after) if retry_after and retry_after.isdigit() else None
                if exc.code == 429 and throttle_waits is not None:
                    if throttled >= len(throttle_waits):
                        raise AzureError(
                            f"{method} {url.split('?')[0]} -> HTTP 429: still throttled after {throttled} retries"
                        ) from exc
                    wait = max(throttle_waits[throttled], retry_after_s or 0)
                    throttled += 1
                    log.warning("HTTP 429 from %s, waiting %gs", url.split("?")[0], wait)
                    time.sleep(wait)
                    continue
                time.sleep(retry_after_s if retry_after_s is not None else 2**attempt)
            except (urllib.error.URLError, TimeoutError) as exc:
                last = exc
                time.sleep(2**attempt)
        raise AzureError(f"{method} {url.split('?')[0]} failed: {last}")

    return call


@dataclass(frozen=True)
class Series:
    dimensions: dict[str, str]
    values: list[float | None]

    def total(self) -> float:
        return sum(v for v in self.values if v is not None)

    def latest(self) -> float | None:
        for v in reversed(self.values):
            if v is not None:
                return v
        return None


class _MetricData(TypedDict, total=False):
    average: float
    total: float
    maximum: float
    minimum: float
    count: float


@dataclass
class ArmClient:
    transport: Transport
    days: int = 30
    now: datetime | None = None

    @property
    def end(self) -> datetime:
        return (self.now or datetime.now(UTC)).replace(second=0, microsecond=0)

    @property
    def start(self) -> datetime:
        return self.end - timedelta(days=self.days)

    def get(self, resource_id: str, api_version: str) -> dict[str, object] | None:
        return self.transport("GET", f"{ARM}{resource_id}?api-version={api_version}", None)

    def post(self, path: str, api_version: str, body: dict[str, object]) -> dict[str, object] | None:
        return self.transport("POST", f"{ARM}{path}?api-version={api_version}", body)

    def _metrics_url(self, resource_id: str, params: dict[str, str]) -> str:
        timespan = f"{self.start:%Y-%m-%dT%H:%MZ}/{self.end:%Y-%m-%dT%H:%MZ}"
        query = {"api-version": METRICS_API, "timespan": timespan, **params}
        return f"{ARM}{resource_id}/providers/microsoft.insights/metrics?" + urllib.parse.urlencode(
            query, quote_via=urllib.parse.quote
        )

    def metrics(
        self,
        resource_id: str,
        name: str,
        aggregation: str,
        interval: str,
        odata_filter: str | None = None,
        namespace: str | None = None,
    ) -> list[Series]:
        """Time series of one metric over the window; empty if the resource or metric does not exist."""
        params = {"metricnames": name, "aggregation": aggregation, "interval": interval}
        if odata_filter:
            params["$filter"] = odata_filter
        if namespace:
            params["metricnamespace"] = namespace
        payload = self.transport("GET", self._metrics_url(resource_id, params), None)
        return parse_series(payload, aggregation)

    def metrics_many(
        self, resource_id: str, names: Sequence[str], aggregations: Sequence[str], interval: str
    ) -> dict[str, dict[str, list[float | None]]]:
        """Several unsplit metrics in one call: lower-cased metric name -> lower-cased aggregation -> values.

        A metric the resource does not have is missing from the result (or comes back empty); a metric that does not
        support one of the aggregations has ``None`` for it.
        """
        params = {"metricnames": ",".join(names), "aggregation": ",".join(aggregations), "interval": interval}
        payload = self.transport("GET", self._metrics_url(resource_id, params), None)
        hours = self.days * 24 if interval == "PT1H" else 0
        return parse_metrics(payload, aggregations, self.start, hours)

    def query_workspace(self, workspace_id: str, query: str) -> list[list[object]]:
        """Rows of the first result table of a Log Analytics query over the window."""
        body: dict[str, object] = {"query": query, "timespan": f"P{self.days}D"}
        payload = self.post(f"{workspace_id}/api/query", "2017-01-01-preview", body)
        tables = payload.get("Tables") if payload else None
        if not isinstance(tables, list) or not tables or not isinstance(tables[0], dict):
            return []
        rows = tables[0].get("Rows")
        return [r for r in rows if isinstance(r, list)] if isinstance(rows, list) else []

    def costs_by_resource(
        self, subscription_id: str, resource_group: str | None = None
    ) -> dict[str, tuple[float, str]]:
        """Actual cost of the window per lower-cased resource id, with the billing currency.

        Without a resource group the whole subscription is queried (one call instead of one per group, which matters
        for the Query API's per-minute quota).
        """
        body: dict[str, object] = {
            "type": "ActualCost",
            "timeframe": "Custom",
            "timePeriod": {"from": f"{self.start:%Y-%m-%dT00:00:00Z}", "to": f"{self.end:%Y-%m-%dT00:00:00Z}"},
            "dataset": {
                "granularity": "None",
                "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
                "grouping": [{"type": "Dimension", "name": "ResourceId"}],
            },
        }
        scope = f"/subscriptions/{subscription_id}" + (f"/resourceGroups/{resource_group}" if resource_group else "")
        url: str | None = f"{ARM}{scope}/providers/Microsoft.CostManagement/query?api-version=2023-11-01"
        out: dict[str, tuple[float, str]] = {}
        while url:
            payload = self.transport("POST", url, body)
            props = payload.get("properties") if payload else None
            if not isinstance(props, dict):
                break
            columns = [c.get("name") for c in props.get("columns", []) if isinstance(c, dict)]
            try:
                i_cost, i_id, i_cur = columns.index("Cost"), columns.index("ResourceId"), columns.index("Currency")
            except ValueError:
                break
            for row in props.get("rows", []):
                key = str(row[i_id]).lower()
                prev = out.get(key, (0.0, ""))[0]
                out[key] = (prev + float(row[i_cost]), str(row[i_cur]))
            next_link = props.get("nextLink")
            url = encode_next_link(next_link) if isinstance(next_link, str) and next_link else None
        return out


def parse_series(payload: dict[str, object] | None, aggregation: str) -> list[Series]:
    if not payload:
        return []
    values = payload.get("value")
    if not isinstance(values, list) or not values or not isinstance(values[0], dict):
        return []
    result: list[Series] = []
    key = aggregation.lower()
    for ts in values[0].get("timeseries", []):
        if not isinstance(ts, dict):
            continue
        dims = {
            str(m["name"]["value"]).lower(): str(m["value"])
            for m in ts.get("metadatavalues", [])
            if isinstance(m, dict) and isinstance(m.get("name"), dict)
        }
        data: list[_MetricData] = [d for d in ts.get("data", []) if isinstance(d, dict)]
        result.append(Series(dims, [d.get(key) for d in data]))  # type: ignore[misc]
    return result


def parse_metrics(
    payload: dict[str, object] | None,
    aggregations: Sequence[str],
    start: datetime | None = None,
    hours: int = 0,
) -> dict[str, dict[str, list[float | None]]]:
    """Per metric name, the first (unsplit) time series as one value list per aggregation.

    With ``start`` and ``hours`` (hourly data) every list covers exactly that window, placed by timestamp: a record
    Azure left out, or a metric that starts later, is a missing hour, so lists of different calls line up.
    """
    out: dict[str, dict[str, list[float | None]]] = {}
    values = payload.get("value") if payload else None
    if not isinstance(values, list):
        return out
    keys = [a.lower() for a in aggregations]
    for metric in values:
        name = metric.get("name") if isinstance(metric, dict) else None
        series = metric.get("timeseries") if isinstance(metric, dict) else None
        if not isinstance(name, dict) or not isinstance(series, list) or not series:
            continue
        data = series[0].get("data") if isinstance(series[0], dict) else None
        points = [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
        if start is not None and hours and all("timeStamp" in d for d in points):
            slots: list[dict[str, object]] = [{} for _ in range(hours)]
            for d in points:
                index = _hour_index(str(d["timeStamp"]), start)
                if index is not None and 0 <= index < hours:
                    slots[index] = d
            points = slots
        out[str(name.get("value", "")).lower()] = {k: [_number(d.get(k)) for d in points] for k in keys}
    return out


def _hour_index(stamp: str, start: datetime) -> int | None:
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int((moment - start).total_seconds() // 3600)


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
