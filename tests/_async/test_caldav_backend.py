# Hand-written source; tools/generate_sync.py derives ../_sync/ from this file.
"""CalDAV backend behaviour the conformance suite cannot set up: servers misbehaving (roadmap 2.1)."""

from __future__ import annotations

import base64
import dataclasses
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import icalendar
import pytest

from calendaring import (
    AsyncBackend,
    AsyncCollection,
    CalendaringError,
    Component,
    ConfigurationError,
    ConflictError,
    NotFoundError,
    PartialResultError,
    SyncTokenError,
    Task,
    UnsupportedError,
)

pytest.importorskip("caldav")

from caldav.collection import Calendar  # noqa: E402
from caldav.compatibility_hints import FeatureSet  # noqa: E402
from caldav.elements.cdav import SupportedCalendarComponentSet  # noqa: E402
from caldav.elements.dav import DisplayName  # noqa: E402
from caldav.lib.url import URL  # noqa: E402

from calendaring._async.caldav import _name_of  # noqa: E402
from calendaring._caldav_features import lists_missing_collections  # noqa: E402
from calendaring._caldav_io import _listed_components, _resource  # noqa: E402


@pytest.fixture
async def collection(xandikos_server: Any) -> AsyncIterator[AsyncCollection]:
    backend = await AsyncBackend.open(
        xandikos_server.url,
        kind="caldav",
        username=xandikos_server.username,
        password=xandikos_server.password,
        features=xandikos_server.config["features"],
    )
    async with backend:
        made = await backend.create_collection("backend-tests", components=(Component.TASK,))
        yield made
        await made.delete_collection()


async def incomplete(*args: Any) -> tuple[list[str], list[str], str | None, bool]:
    """A sync report caldav gave up on: no token, truncated (Stalwart's initial sync)."""
    return [], [], None, True


async def test_an_incomplete_initial_sync_falls_back_to_listing_etags(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = await collection.add_task(summary="listed anyway")
    monkeypatch.setattr(collection._backend._dav, "sync", incomplete)  # type: ignore[attr-defined]
    result = await collection.changes()
    assert [i.native_id for i in result.changed] == [stored.native_id]
    later = await collection.add_task(summary="later")
    assert [i.native_id for i in (await collection.changes(result.token)).changed] == [later.native_id]


async def test_an_incomplete_incremental_sync_asks_to_start_again(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = (await collection.changes()).token
    monkeypatch.setattr(collection._backend._dav, "sync", incomplete)  # type: ignore[attr-defined]
    with pytest.raises(SyncTokenError):
        await collection.changes(token)


async def test_a_listed_calendar_that_is_not_there_is_left_out(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bedework lists a ``tasks/`` it then answers 404 for; a calendar deleted meanwhile looks the same."""
    caldav_collection: Any = collection
    backend = caldav_collection._backend
    real = await backend._dav.calendars()
    ghost = Calendar(client=backend._dav.client, url=URL.objectify(caldav_collection.url).join("../ghost/"))
    monkeypatch.setattr(backend._dav, "calendars", lambda: _returning([*real, ghost]))
    assert collection.id in [c.id for c in await backend.collections()]
    assert len(await backend.collections()) == len(real)


async def test_a_listed_calendar_that_is_not_there_is_left_out_where_the_listing_says_otherwise(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bedework 5 lists its ghost ``tasks/`` with a display name and a component set, all a listing could say."""
    caldav_collection: Any = collection
    backend = caldav_collection._backend
    features = backend._dav.client.features
    if "propfind.listed-members-exist" not in features.FEATURES:
        pytest.skip("caldav up to 3.7 has no propfind.listed-members-exist hint")
    features.set_feature("propfind.listed-members-exist", {"support": "broken"})
    real = await backend._dav.calendars()
    ghost = Calendar(
        client=backend._dav.client,
        url=URL.objectify(caldav_collection.url).join("../ghost/"),
        props={DisplayName.tag: "tasks", SupportedCalendarComponentSet.tag: ["VTODO"]},
    )
    monkeypatch.setattr(backend._dav, "calendars", lambda: _returning([*real, ghost]))
    assert [c.id for c in await backend.collections()] == [_name_of(str(c.url)) for c in real]


async def _returning(value: Any) -> Any:
    return value


async def test_listing_collections_costs_the_same_however_many_there_are(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One PROPFIND per calendar took 268 s for 469 calendars on a Synology; the listing alone takes 6 s."""
    backend: Any = collection._backend
    if not all(_listed_components(c) for c in await backend._dav.calendars()):
        pytest.skip("the listing kept no component set: caldav up to 3.7 keeps only the display name")
    if lists_missing_collections(backend._dav.client.features):
        pytest.skip("where the listing names calendars that are not there, each is asked")
    client = backend._dav.client
    request = client.request
    methods: list[str] = []

    async def counted(url: Any, method: str = "GET", *args: Any, **kwargs: Any) -> Any:
        methods.append(method)
        return await request(url, method, *args, **kwargs)

    monkeypatch.setattr(client, "request", counted)
    one = await backend.collections()
    one_propfinds, methods[:] = methods.count("PROPFIND"), []
    assert one_propfinds >= 1  # the counting sees the requests at all
    monkeypatch.setattr(client, "request", request)
    other = await backend.create_collection("backend-tests-2", components=(Component.TASK,))
    try:
        monkeypatch.setattr(client, "request", counted)
        two = await backend.collections()
        assert len(two) == len(one) + 1
        assert methods.count("PROPFIND") == one_propfinds
        assert {c.id: c.components for c in two}[collection.id] == {Component.TASK}
    finally:
        monkeypatch.setattr(client, "request", request)
        await other.delete_collection()


async def test_a_token_is_bearer_auth() -> None:
    backend = await AsyncBackend.open("https://dav.example.com/", kind="caldav", token="s3cret")
    async with backend:
        assert backend.native.auth_type == "bearer"  # type: ignore[attr-defined]
        assert backend.native.password in ("s3cret", b"s3cret")  # type: ignore[attr-defined]  # bytes in sync mode


async def test_an_option_caldav_does_not_take_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError, match="no_such_option"):
        await AsyncBackend.open("https://dav.example.com/", kind="caldav", no_such_option=1)


async def test_a_calendar_is_not_asked_for_what_the_server_cannot_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Infomaniak and CCS refuse any MKCALENDAR naming VJOURNAL; their hints say so."""
    asked: list[list[str]] = []

    async def make_calendar(name: str, components: list[str]) -> Any:
        asked.append(components)
        raise CalendaringError("not sent in this test")

    backend = await AsyncBackend.open(
        "https://dav.example.com/", kind="caldav", features={"save-load.journal": {"support": "unsupported"}}
    )
    async with backend:
        monkeypatch.setattr(backend._dav, "make_calendar", make_calendar)  # type: ignore[attr-defined]
        with pytest.raises(UnsupportedError):
            await backend.create_collection("journal", components=(Component.JOURNAL,))
        assert asked == []
        with pytest.raises(CalendaringError, match="not sent"):
            await backend.create_collection("both", components=(Component.EVENT, Component.JOURNAL))
        assert asked == [["VEVENT"]]


async def test_a_rename_that_moves_the_calendar_follows_it(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zimbra names a calendar's URL after its display name, so a rename moves the calendar."""
    backend = collection._backend
    moved_to = await backend.create_collection("moved-to", components=(Component.TASK,))
    dav = backend._dav  # type: ignore[attr-defined]
    calendars, set_display_name = dav.calendars, dav.set_display_name

    async def renamed_elsewhere(calendar: Any, name: str) -> None:
        await set_display_name(moved_to.calendar, name)  # type: ignore[attr-defined]

    old_url = collection.url  # type: ignore[attr-defined]

    async def without_the_old_url() -> list[Any]:
        return [c for c in await calendars() if str(c.url).rstrip("/") + "/" != old_url]

    monkeypatch.setattr(dav, "set_display_name", renamed_elsewhere)
    monkeypatch.setattr(dav, "calendars", without_the_old_url)
    old = collection.id
    await collection.set_name("Renamed")
    assert collection.id == moved_to.id != old
    assert (await backend.collection(collection.id)).name == "Renamed"
    monkeypatch.undo()
    await (await backend.collection(old)).delete_collection()  # still there in this simulation


async def test_a_rename_does_not_guess_between_calendars_of_the_same_name(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = collection._backend
    made = [await backend.create_collection(name, components=(Component.TASK,)) for name in ("one", "two")]
    dav = backend._dav  # type: ignore[attr-defined]
    calendars, set_display_name = dav.calendars, dav.set_display_name
    old_url = collection.url  # type: ignore[attr-defined]

    async def renamed_twice(calendar: Any, name: str) -> None:
        for other in made:
            await set_display_name(other.calendar, name)  # type: ignore[attr-defined]

    async def without_the_old_url() -> list[Any]:
        return [c for c in await calendars() if str(c.url).rstrip("/") + "/" != old_url]

    monkeypatch.setattr(dav, "set_display_name", renamed_twice)
    monkeypatch.setattr(dav, "calendars", without_the_old_url)
    old = collection.id
    await collection.set_name("Renamed")
    assert collection.id == old
    monkeypatch.undo()
    for other in made:
        await other.delete_collection()


async def test_wire_bytes_are_sent_as_given(collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch) -> None:
    # icalendar would fold this line.  Xandikos refolds what it stores, so what is checked is the PUT.
    client = collection._backend._dav.client  # type: ignore[attr-defined]
    put = client.put
    sent: list[bytes] = []

    async def spy(url: str, body: bytes, headers: Any = None) -> Any:
        sent.append(bytes(body))
        return await put(url, body, headers)

    monkeypatch.setattr(client, "put", spy)
    data = Task.new(summary="placeholder")
    payload = data.to_ical().replace(b"SUMMARY:placeholder", b"SUMMARY:" + b"x" * 100)
    written = await collection.add(data, wire=payload)
    written = await collection.save(written, wire=payload.replace(b"SUMMARY:", b"SUMMARY;X-SAVED=1:"))
    assert sent == [payload, payload.replace(b"SUMMARY:", b"SUMMARY;X-SAVED=1:")]
    assert written.native_id is not None
    reread = await collection.get_by_native_id(written.native_id)
    assert reread.wire is not None
    assert Task.from_ical(reread.wire) == reread


async def test_a_dropped_vtimezone_is_put_back_on_read(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CCS stores TZID=Europe/Oslo but not its VTIMEZONE, which RFC 5545 section 3.2.19 requires."""
    client = collection._backend._dav.client  # type: ignore[attr-defined]
    put = client.put

    async def dropping(url: str, body: bytes, headers: Any = None) -> Any:
        calendar = icalendar.Calendar.from_ical(body)
        calendar.subcomponents = [c for c in calendar.subcomponents if c.name != "VTIMEZONE"]
        return await put(url, calendar.to_ical(), headers)

    monkeypatch.setattr(client, "put", dropping)
    due = datetime(2026, 11, 20, 10, tzinfo=ZoneInfo("Europe/Oslo"))
    stored = await collection.add_task(summary="zoned", end=due)
    read = await collection.get_by_native_id(stored.native_id or "")
    assert read.wire is not None
    assert b"VTIMEZONE" not in read.wire
    assert [str(tz["TZID"]) for tz in read.icalendar.walk("VTIMEZONE")] == ["Europe/Oslo"]
    assert isinstance(read.component, icalendar.Todo)
    assert read.component.end == due


def weakened(collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ETag read from the server weak, as GMX hands them out."""
    stored = collection._stored  # type: ignore[attr-defined]
    monkeypatch.setattr(
        collection, "_stored", lambda obj: dataclasses.replace(stored(obj), etag="W/" + stored(obj).etag)
    )


async def test_a_weak_etag_still_refuses_a_stale_write(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = await collection.add_task(summary="weak")
    weakened(collection, monkeypatch)
    mine = await collection.get_by_native_id(stored.native_id or "")
    theirs = await collection.get_by_native_id(stored.native_id or "")
    assert (mine.etag or "").startswith("W/")
    theirs.component["SUMMARY"] = "theirs"
    await theirs.save()
    mine.component["SUMMARY"] = "mine"
    with pytest.raises(ConflictError):
        await mine.save()
    with pytest.raises(ConflictError):
        await collection.delete(mine)
    fresh = await collection.get_by_native_id(stored.native_id or "")
    fresh.component["SUMMARY"] = "fresh"
    await fresh.save()
    await collection.delete(await collection.get_by_native_id(stored.native_id or ""))
    with pytest.raises(NotFoundError):
        await collection.get_by_native_id(stored.native_id or "")


def test_a_native_id_with_a_slash_round_trips(collection: AsyncCollection) -> None:
    # Xandikos refuses such a name, so this checks the mapping, not a server.
    caldav_collection: Any = collection
    href = caldav_collection._href("a/b.ics")
    assert href == caldav_collection.url + "a%2Fb.ics"
    assert _name_of(href) == "a/b.ics"


async def test_a_token_from_elsewhere_is_refused(collection: AsyncCollection) -> None:
    caldav_collection: Any = collection
    foreign = base64.urlsafe_b64encode(b'{"collection": "other", "sync-token": "t1"}').decode()
    for token in (foreign, "not base64!", base64.urlsafe_b64encode(b"[]").decode()):
        with pytest.raises(SyncTokenError):
            caldav_collection._decode_server_token(token)
    assert caldav_collection._decode_server_token(caldav_collection._encode_server_token("t1")) == "t1"


BAD_TODO = (  # DUE:2026-10-20 is not a valid DATE; some client wrote it
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//some client//EN\r\nBEGIN:VTODO\r\nUID:from-phone\r\n"
    b"DTSTAMP:20261001T000000Z\r\nSUMMARY:buy milk\r\nDUE:2026-10-20\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"
)


@pytest.fixture
async def radicale_collection(radicale_server: Any) -> AsyncIterator[AsyncCollection]:
    """Radicale, declared without case-sensitive text search, so caldav filters every search result itself.

    Radicale has it since 3.9.0, and caldav's hints say so from the release after 3.7.0.
    """
    features = {**radicale_server.config["features"], "search.text.case-sensitive": {"support": "unsupported"}}
    backend = await AsyncBackend.open(
        radicale_server.url,
        kind="caldav",
        username=radicale_server.username,
        password=radicale_server.password,
        features=features,
    )
    async with backend:
        made = await backend.create_collection("backend-tests", components=(Component.TASK,))
        yield made
        await made.delete_collection()


def serve_broken(collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve BAD_TODO as if the server stored it: in every search, below caldav's own filtering, and in sync.

    Servers check what they are given (Xandikos, Radicale), so it cannot be stored for real.
    """
    caldav_collection: Any = collection
    calendar = caldav_collection.calendar
    url = caldav_collection.url + "from-phone.ics"
    build = calendar._request_report_build_resultlist

    def broken(calendar: Any) -> Any:
        return _resource(calendar.client, calendar, url, BAD_TODO, "VTODO", '"bad"')._keep_raw_data(BAD_TODO.decode())

    async def with_broken(*args: Any, **kwargs: Any) -> Any:
        response, objects = await build(*args, **kwargs)
        return response, [*objects, broken(calendar)]

    monkeypatch.setattr(calendar, "_request_report_build_resultlist", with_broken)
    dav = caldav_collection._backend._dav
    sync = dav.sync

    async def sync_too(*args: Any) -> tuple[list[str], list[str], str | None, bool]:
        hrefs, gone, token, incomplete = await sync(*args)
        return [*hrefs, url], gone, token, incomplete

    monkeypatch.setattr(dav, "sync", sync_too)
    multiget = dav.multiget

    async def multiget_too(calendar: Any, urls: list[str]) -> list[Any]:
        # caldav's multiget does not parse what it fetches, so serving it here skips nothing of caldav's.
        found = await multiget(calendar, [u for u in urls if u != url])
        return [*found, broken(calendar)] if url in urls else found

    monkeypatch.setattr(dav, "multiget", multiget_too)


async def check_partial_results(collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch) -> None:
    good = await collection.add_task(summary="good task")
    serve_broken(collection, monkeypatch)
    with pytest.raises(PartialResultError) as info:
        await collection.search()
    assert [i.uid for i in info.value.results] == [good.uid]
    assert [(b.native_id, b.wire) for b in info.value.broken] == [("from-phone.ics", BAD_TODO)]
    with pytest.raises(PartialResultError) as changes:
        await collection.changes()
    assert [i.uid for i in changes.value.results.changed] == [good.uid]
    assert [b.wire for b in changes.value.broken] == [BAD_TODO]


async def test_an_object_that_does_not_parse_gives_partial_results(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await check_partial_results(collection, monkeypatch)


CALDAV_815 = pytest.mark.xfail(
    raises=ValueError,
    strict=True,
    reason="caldav's own result filter fails on an object that does not parse: "
    "https://github.com/python-caldav/caldav/issues/815",
)


@CALDAV_815
async def test_partial_results_where_caldav_filters_every_search(
    radicale_collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await check_partial_results(radicale_collection, monkeypatch)


@CALDAV_815
async def test_get_of_an_object_that_does_not_parse_says_so(
    collection: AsyncCollection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server returns the object for its own UID; caldav's UID lookup then filters it, and fails."""
    serve_broken(collection, monkeypatch)
    with pytest.raises(CalendaringError):
        await collection.get("from-phone")


@pytest.mark.skipif("multiget.deleted" not in FeatureSet.FEATURES, reason="caldav has no multiget.deleted hint yet")
async def test_a_deleted_object_is_not_read_back_where_multiget_still_serves_it(
    xandikos_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zimbra answers a GET of a deleted object with 404, and a multiget of it with the old data."""
    features = {**xandikos_server.config["features"], "multiget.deleted": {"support": "broken"}}
    backend = await AsyncBackend.open(
        xandikos_server.url,
        kind="caldav",
        username=xandikos_server.username,
        password=xandikos_server.password,
        features=features,
    )
    async with backend:
        collection = await backend.create_collection("multiget-ghosts", components=(Component.TASK,))
        try:
            native: Any = collection  # the CalDAV collection, for its calendar and its DAV client
            live = await collection.add_task(summary="kept")
            assert live.native_id is not None
            read = await collection.get_by_native_id(live.native_id)
            assert (read.uid, read.etag) == (live.uid, live.etag), "read with a GET, ETag and all"
            stored = await collection.add_task(summary="deleted")
            assert stored.native_id is not None
            ghost = await native._backend._dav.multiget(native.calendar, [native._href(stored.native_id)])
            await stored.delete()

            async def haunted(calendar: Any, urls: list[str]) -> list[Any]:
                return list(ghost)

            monkeypatch.setattr(native._backend._dav, "multiget", haunted)
            with pytest.raises(NotFoundError):
                await collection.get_by_native_id(stored.native_id)
        finally:
            await collection.delete_collection()
