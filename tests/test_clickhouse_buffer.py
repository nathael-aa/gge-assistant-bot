import json

from observability.client import ClickHouseClient
from observability.config import ClickHouseSettings


def _client(**overrides):
    return ClickHouseClient(ClickHouseSettings(**overrides))


def _ids(client, table):
    return [json.loads(payload)["i"] for payload in client._buffers[table]]


def test_buffer_keeps_the_newest_rows_when_full():
    client = _client(max_entries=3)

    for i in range(5):
        client.enqueue("errors", {"i": i})

    assert _ids(client, "errors") == [2, 3, 4]
    assert client.rows_dropped_full == 2


def test_eviction_takes_the_oldest_row_of_the_longest_queue():
    client = _client(max_entries=4)
    for i in range(3):
        client.enqueue("commands", {"i": i})
    client.enqueue("votes", {"i": 100})

    client.enqueue("votes", {"i": 101})

    assert _ids(client, "commands") == [1, 2]
    assert _ids(client, "votes") == [100, 101]


def test_a_disabled_client_queues_nothing():
    client = _client(enabled=False)

    client.enqueue("errors", {"i": 1})

    assert client._buffers == {}
