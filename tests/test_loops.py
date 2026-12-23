import asyncio

import pytest

import lolbot.bot.loops as loops
from lolbot import services
from lolbot.db import PlayerRepository
from lolbot.api import NoOngoingMatch, RiotAPIError
from tests.conftest import DISCORD_MAXIME, DISCORD_SEAN, PUUID_MAXIME, PUUID_SEAN, run


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs.get("embed")))


@pytest.fixture
def channel(monkeypatch, riot_client):
    """A fake Discord channel in front of the loop, with the settle wait removed.

    The wait is shortened through its constant rather than by patching
    asyncio.sleep, which would affect every coroutine in the process.
    """
    fake = FakeChannel()
    monkeypatch.setattr(loops.bot, "get_channel", lambda _id: fake)
    monkeypatch.setattr(loops, "POST_MATCH_SETTLE_SECONDS", 0)
    monkeypatch.setattr(services, "get_champions", lambda: {157: "Yasuo", 412: "Leona"})
    monkeypatch.setattr(riot_client, "get_ranked_entry", lambda puuid: None)
    loops.ongoing_matches.clear()
    loops.pending_recaps.clear()
    loops.rank_snapshots.clear()
    yield fake
    loops.ongoing_matches.clear()
    loops.pending_recaps.clear()
    loops.rank_snapshots.clear()


def tick():
    run(loops.check_players_in_game.coro())


def in_game(puuid):
    return {"gameId": 42, "gameType": 420, "players": [puuid, "teammate"], "champions": [157, 412]}


def test_players_starting_the_same_game_get_a_single_announcement(seeded_roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    tick()
    assert len(channel.sent) == 1
    content = channel.sent[0][0]
    assert "Maxime" in content and "Sean" in content and "Yasuo" in content


def test_only_the_announced_player_is_reported(seeded_roster, channel, monkeypatch, riot_client):
    def current(puuid):
        if puuid == PUUID_SEAN:
            return in_game(puuid)
        raise NoOngoingMatch("none")

    monkeypatch.setattr(riot_client, "get_current_match", current)
    tick()
    assert len(channel.sent) == 1 and "Maxime" not in channel.sent[0][0]


def test_the_recap_is_posted_when_a_game_ends(seeded_roster, channel, monkeypatch, riot_client):
    match = {
        "gameType": 420,
        "duration": "27:04",
        "participants": [
            {"puuid": PUUID_SEAN, "champion": "Yasuo", "kills": 12, "deaths": 2, "assists": 7,
             "win": True, "cs": 210, "gold": 15000},
            {"puuid": PUUID_MAXIME, "champion": "Leona", "kills": 1, "deaths": 9, "assists": 20,
             "win": False, "cs": 40, "gold": 9000},
        ],
    }

    def current(puuid):
        if puuid == PUUID_SEAN:
            return in_game(puuid)
        raise NoOngoingMatch("none")

    monkeypatch.setattr(riot_client, "get_current_match", current)
    monkeypatch.setattr(riot_client, "get_last_match_id", lambda puuid: "EUW_1")
    monkeypatch.setattr(riot_client, "get_match_data", lambda _id: match)

    tick()
    assert "Yasuo" in channel.sent[0][0]

    # Sean's game ends
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: (_ for _ in ()).throw(NoOngoingMatch("none")))
    channel.sent.clear()
    tick()
    assert "Sean a retourné" in channel.sent[0][0]
    assert channel.sent[0][1].title == "Dernier match de Sean"
    assert loops.ongoing_matches == {}


def _shared_match(sean_wins=True, maxime_wins=True):
    return {
        "gameType": 420,
        "duration": "27:04",
        "participants": [
            {"puuid": PUUID_SEAN, "champion": "Yasuo", "kills": 12, "deaths": 2, "assists": 7,
             "win": sean_wins, "cs": 210, "gold": 15000},
            {"puuid": PUUID_MAXIME, "champion": "Leona", "kills": 1, "deaths": 9, "assists": 20,
             "win": maxime_wins, "cs": 40, "gold": 9000},
        ],
    }


def _end_game(monkeypatch, riot_client, match):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: (_ for _ in ()).throw(NoOngoingMatch("none")))
    monkeypatch.setattr(riot_client, "get_last_match_id", lambda puuid: "EUW_1")
    monkeypatch.setattr(riot_client, "get_match_data", lambda _id: match)


def test_players_in_the_same_game_get_a_single_recap(seeded_roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    channel.sent.clear()

    _end_game(monkeypatch, riot_client, _shared_match(sean_wins=True, maxime_wins=False))
    tick()
    assert len(channel.sent) == 1
    content, embed = channel.sent[0]
    assert "Sean a gagné" in content and "Maxime a perdu" in content
    assert embed.title == "Dernier match de Maxime, Sean" or embed.title == "Dernier match de Sean, Maxime"
    assert "`M` Maxime" in embed.description and "`S` Sean" in embed.description
    assert "M Leona" in embed.fields[1].value and "S Yasuo" in embed.fields[0].value
    assert loops.ongoing_matches == {} and loops.pending_recaps == {}


def test_the_recap_waits_until_every_player_has_left_the_game(seeded_roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    channel.sent.clear()

    still_in = {PUUID_MAXIME}

    def current(puuid):
        if puuid in still_in:
            return in_game(puuid)
        raise NoOngoingMatch("none")

    _end_game(monkeypatch, riot_client, _shared_match())
    monkeypatch.setattr(riot_client, "get_current_match", current)
    tick()
    assert channel.sent == []

    still_in.clear()
    tick()
    assert len(channel.sent) == 1
    assert "Sean a gagné" in channel.sent[0][0] and "Maxime a gagné" in channel.sent[0][0]


def test_a_failed_poll_does_not_end_the_game(seeded_roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    channel.sent.clear()

    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: (_ for _ in ()).throw(RiotAPIError("boom")))
    tick()
    assert channel.sent == [] and len(loops.ongoing_matches) == 2


def test_a_player_added_mid_flight_is_picked_up(roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: (_ for _ in ()).throw(NoOngoingMatch("none")))
    tick()
    assert channel.sent == []

    roster.add("Maxime", DISCORD_MAXIME, PUUID_MAXIME)
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    assert "Maxime" in channel.sent[0][0]


def test_an_untracked_game_type_is_announced_but_not_recapped(seeded_roster, channel, monkeypatch, riot_client):
    def current(puuid):
        if puuid == PUUID_SEAN:
            return {"gameId": 7, "gameType": 9999, "players": [puuid], "champions": [157]}
        raise NoOngoingMatch("none")

    monkeypatch.setattr(riot_client, "get_current_match", current)
    tick()
    assert "non détectée" in channel.sent[0][0]
    assert loops.ongoing_matches[PUUID_SEAN] == 0

    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: (_ for _ in ()).throw(NoOngoingMatch("none")))
    channel.sent.clear()
    tick()
    assert channel.sent == []


def test_a_riot_api_failure_for_one_player_does_not_stop_the_others(seeded_roster, channel, monkeypatch, riot_client):
    def current(puuid):
        if puuid == PUUID_SEAN:
            raise RiotAPIError("boom")
        return in_game(puuid)

    monkeypatch.setattr(riot_client, "get_current_match", current)
    tick()
    assert len(channel.sent) == 1 and "Maxime" in channel.sent[0][0]


def test_a_missing_channel_ends_the_tick_quietly(roster, monkeypatch):
    async def failing_fetch(channel_id):
        raise RiotAPIError("no channel")

    monkeypatch.setattr(loops.bot, "get_channel", lambda _id: None)
    monkeypatch.setattr(loops.bot, "fetch_channel", failing_fetch)
    tick()  # must not raise


def test_a_broken_database_skips_the_tick_instead_of_killing_the_loop(roster, channel, monkeypatch, riot_client):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    roster.close()
    tick()  # must swallow the failure
    assert channel.sent == []

    roster = PlayerRepository(str(roster.path))
    monkeypatch.setattr(services, "get_players", lambda: roster)
    roster.add("Sean", DISCORD_SEAN, PUUID_SEAN)
    tick()
    assert "Sean" in channel.sent[0][0]
    roster.close()


def test_yannis_still_gets_the_shoutout(roster, channel, monkeypatch, riot_client):
    roster.add("Yannis", DISCORD_SEAN, PUUID_SEAN)
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    assert "@everyone Yannis" in channel.sent[0][0]


def test_the_loop_does_not_block_the_event_loop_while_riot_is_slow(seeded_roster, channel, monkeypatch, riot_client):
    """Regression: a rate-limit sleep used to freeze Discord heartbeats."""
    import time

    def slow_current(puuid):
        time.sleep(0.05)  # stands in for the retry sleep in RiotClient._request
        raise NoOngoingMatch("none")

    monkeypatch.setattr(riot_client, "get_current_match", slow_current)

    async def scenario():
        ticks = []

        async def heartbeat():
            while True:
                await asyncio.sleep(0.01)
                ticks.append(1)

        hb = asyncio.create_task(heartbeat())
        await loops.check_players_in_game.coro()
        hb.cancel()
        return ticks

    ticks = run(scenario())
    # 2 players x 50ms of blocking = 100ms; a frozen loop would yield ~0
    assert len(ticks) > 5, f"event loop starved during Riot calls ({len(ticks)} ticks)"


def _rank_sequence(monkeypatch, riot_client, *ranks):
    """Serve the given ranks one after the other: before the game, then after it."""
    queue = list(ranks)
    monkeypatch.setattr(riot_client, "get_ranked_entry", lambda puuid: queue.pop(0))


def _play_ranked_game(monkeypatch, riot_client, channel, match):
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid) if puuid == PUUID_SEAN else (_ for _ in ()).throw(NoOngoingMatch("none")))
    tick()
    channel.sent.clear()
    _end_game(monkeypatch, riot_client, match)
    tick()
    return channel.sent[0][0]


def test_a_ranked_recap_shows_the_lp_won_and_the_new_rank(seeded_roster, channel, monkeypatch, riot_client):
    _rank_sequence(
        monkeypatch, riot_client,
        {"tier": "GOLD", "division": "II", "lp": 45}, {"tier": "GOLD", "division": "II", "lp": 64},
    )
    content = _play_ranked_game(monkeypatch, riot_client, channel, _shared_match())
    assert "+19 LP" in content and "GOLD II 64 LP" in content
    assert "RANK UP" not in content and "GRINDING EST RÉEL" not in content
    assert loops.rank_snapshots == {}


def test_a_ranked_recap_shows_the_lp_lost(seeded_roster, channel, monkeypatch, riot_client):
    _rank_sequence(
        monkeypatch, riot_client,
        {"tier": "GOLD", "division": "II", "lp": 45}, {"tier": "GOLD", "division": "II", "lp": 27},
    )
    content = _play_ranked_game(monkeypatch, riot_client, channel, _shared_match(sean_wins=False))
    assert "-18 LP" in content and "GOLD II 27 LP" in content


def test_a_division_promotion_gets_a_rank_up_message(seeded_roster, channel, monkeypatch, riot_client):
    _rank_sequence(
        monkeypatch, riot_client,
        {"tier": "IRON", "division": "IV", "lp": 90}, {"tier": "IRON", "division": "III", "lp": 8},
    )
    content = _play_ranked_game(monkeypatch, riot_client, channel, _shared_match())
    assert "+18 LP" in content and "RANK UP" in content
    assert "IRON IV" in content and "IRON III" in content and "GRINDING EST RÉEL" not in content


def test_a_tier_promotion_gets_the_big_message(seeded_roster, channel, monkeypatch, riot_client):
    _rank_sequence(
        monkeypatch, riot_client,
        {"tier": "PLATINUM", "division": "I", "lp": 95}, {"tier": "EMERALD", "division": "IV", "lp": 10},
    )
    content = _play_ranked_game(monkeypatch, riot_client, channel, _shared_match())
    assert "+15 LP" in content and "GRINDING EST RÉEL" in content and "RANK UP" not in content
    assert "PLATINUM I" in content and "EMERALD IV" in content


def test_a_normal_game_recap_has_no_rank_line(seeded_roster, channel, monkeypatch, riot_client):
    _rank_sequence(monkeypatch, riot_client, {"tier": "GOLD", "division": "II", "lp": 45})
    match = {**_shared_match(), "gameType": 400}
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: {**in_game(puuid), "gameType": 400} if puuid == PUUID_SEAN else (_ for _ in ()).throw(NoOngoingMatch("none")))
    tick()
    channel.sent.clear()
    _end_game(monkeypatch, riot_client, match)
    tick()
    assert "LP" not in channel.sent[0][0]


def test_the_recap_is_still_posted_when_the_rank_lookup_fails(seeded_roster, channel, monkeypatch, riot_client):
    def boom(puuid):
        raise RiotAPIError("down")

    monkeypatch.setattr(riot_client, "get_ranked_entry", boom)
    content = _play_ranked_game(monkeypatch, riot_client, channel, _shared_match())
    assert "Sean a retourné" in content and "LP" not in content


def test_a_ranked_group_recap_lists_each_player_rank(seeded_roster, channel, monkeypatch, riot_client):
    ranks = {
        PUUID_SEAN: [{"tier": "GOLD", "division": "II", "lp": 45}, {"tier": "GOLD", "division": "II", "lp": 64}],
        PUUID_MAXIME: [{"tier": "SILVER", "division": "I", "lp": 50}, {"tier": "SILVER", "division": "I", "lp": 31}],
    }
    monkeypatch.setattr(riot_client, "get_ranked_entry", lambda puuid: ranks[puuid].pop(0))
    monkeypatch.setattr(riot_client, "get_current_match", lambda puuid: in_game(puuid))
    tick()
    channel.sent.clear()
    _end_game(monkeypatch, riot_client, _shared_match(sean_wins=True, maxime_wins=False))
    tick()
    content = channel.sent[0][0]
    assert "Sean : **+19 LP**" in content and "Maxime : **-19 LP**" in content
