import asyncio
import logging
from discord.ext import tasks
from discord import TextChannel

from lolbot import services
from lolbot.api import Match, OngoingMatch, RankEntry, NoOngoingMatch, RiotAPIError
from lolbot.settings import DISCORD_CHANNEL
from lolbot.db import PlayerInfos

from .api_worker import run_blocking
from .bot_instance import bot
from .helpers import generate_group_match_info_response
from .roster import PlayerActionError, list_players

logger = logging.getLogger(__name__)

# Tracks active matches: player puuid → gameId (0 = untracked game type)
ongoing_matches: dict[str, int] = {}

# Players whose game has ended, waiting for the other tracked players of the same game
# (gameId → players) so that a single recap is posted per match.
pending_recaps: dict[int, list[PlayerInfos]] = {}

# Solo/Duo rank of each player of a ranked game, taken when it starts (None = unranked)
# so that the recap can tell how many LP were won or lost.
rank_snapshots: dict[str, RankEntry | None] = {}

# Riot needs a moment to publish match data once a game ends.
POST_MATCH_SETTLE_SECONDS = 60

GAME_TYPE_MESSAGES = {
    400: lambda mention, champ: f"{mention} remet les crampons pour une nouvelle game avec **{champ}**",
    420: lambda mention, champ: f"Omg {mention} part en ranked avec **{champ}** ! Tout pour les e-points",
    430: lambda mention, _: f"{mention} a lancé une normale classique vanille #aucuneDraftAucunFun. Je vais même pas dire sur quel champ t'es pour la peine...",
    450: lambda mention, champ: f"{mention} veut chill et part en ARAM avec **{champ}**",
    900: lambda mention, _: f"{mention} joue au mode clash... (Qui fait ça?)",
    2400: lambda mention, champ: f"{mention} part en ARAM tout chaotique avec **{champ}**",
}

# Same messages for several players starting the same game: (names, names with champions).
GROUP_GAME_TYPE_MESSAGES = {
    400: lambda names, champs: f"{champs} remettent les crampons pour une nouvelle game",
    420: lambda names, champs: f"Omg {champs} partent en ranked ensemble ! Tout pour les e-points",
    430: lambda names, champs: f"{names} ont lancé une normale classique vanille #aucuneDraftAucunFun. Je vais même pas dire sur quels champs vous êtes pour la peine...",
    450: lambda names, champs: f"{champs} veulent chill et partent en ARAM",
    900: lambda names, champs: f"{names} jouent au mode clash... (Qui fait ça?)",
    2400: lambda names, champs: f"{champs} partent en ARAM tout chaotique",
}


RANKED_QUEUE = 420


async def _fetch_rank(player_info: PlayerInfos) -> tuple[bool, RankEntry | None]:
    """Return (fetched, rank); a failed lookup must never get in the way of the announcements."""
    try:
        return True, await run_blocking(services.get_riot_client().get_ranked_entry, player_info["puuid"])
    except Exception as e:
        logger.warning("Could not fetch the rank of %s: %s", player_info["name"], e)
        return False, None


def _mention(player_info: PlayerInfos) -> str:
    return "OMG OMG @everyone Yannis" if player_info["name"] == "Yannis" else player_info["name"]


def _champion(player_info: PlayerInfos, match_data: OngoingMatch) -> str:
    idx = match_data["players"].index(player_info["puuid"])
    return services.get_champions().get(match_data["champions"][idx], "un champion inconnu")


def generate_group_in_game_message(entries: list[tuple[PlayerInfos, OngoingMatch]]) -> str:
    """One announcement for every tracked player who just started the same game."""
    if len(entries) == 1:
        return generate_in_game_message(*entries[0])
    names = ", ".join(_mention(p) for p, _ in entries)
    champs = ", ".join(f"{_mention(p)} (**{_champion(p, m)}**)" for p, m in entries)
    builder = GROUP_GAME_TYPE_MESSAGES.get(entries[0][1].get("gameType", ""))
    return builder(names, champs) if builder else f"{names} ont lancé une game non détectée par le système (blip-bloup le robot à un problème)"


def generate_in_game_message(player_info: PlayerInfos, match_data: OngoingMatch) -> str:
    champion = _champion(player_info, match_data)
    mention = _mention(player_info)
    game_type = match_data.get("gameType", "")
    builder = GAME_TYPE_MESSAGES.get(game_type)
    return builder(mention, champion) if builder else f"{mention} a lancé une game non détectée par le système (blip-bloup le robot à un problème)"


# Riot's app-level limit is 100 requests per 2 minutes. Each pass costs one request per
# player, so at 10s a 4-player roster uses 48 (and ~8 players would still fit). Polling
# faster than this throttles the bot, and a 429 stalls every player's notification because
# the loop is serial.
POLL_SECONDS = 10


async def _rank_changes(players: list[PlayerInfos], match_data: Match) -> dict[str, tuple[RankEntry | None, RankEntry | None]]:
    """Rank before/after a ranked game for every player whose starting rank was recorded."""
    changes = {}
    for player_info in players:
        puuid = player_info["puuid"]
        if puuid not in rank_snapshots:
            continue
        before = rank_snapshots.pop(puuid)
        if match_data["gameType"] != RANKED_QUEUE:
            continue
        fetched, after = await _fetch_rank(player_info)
        if fetched:
            changes[puuid] = (before, after)
    return changes


@tasks.loop(seconds=POLL_SECONDS)
async def check_players_in_game() -> None:
    """Check if players are currently in a game and notify the Discord channel."""
    # The roster can change at any time, so it is re-read on every tick. A database
    # failure must not kill the task, otherwise monitoring stops until the next restart.
    try:
        roster = list_players()
    except PlayerActionError as e:
        logger.error("Could not read the player roster: %s", e)
        return

    channel: TextChannel = bot.get_channel(DISCORD_CHANNEL)
    if channel is None:
        try:
            channel = await bot.fetch_channel(DISCORD_CHANNEL)
        except Exception as e:
            logger.error("Failed to fetch channel %s: %s", DISCORD_CHANNEL, e)
            return

    # A player removed from the roster mid-game must not hold back the recap of their partners.
    roster_puuids = {p["puuid"] for p in roster}
    for stale in [puuid for puuid in ongoing_matches if puuid not in roster_puuids]:
        ongoing_matches.pop(stale)
        rank_snapshots.pop(stale, None)

    # Players who start the same game during this pass are announced together.
    new_games: dict[int, list[tuple[PlayerInfos, OngoingMatch]]] = {}

    for player_info in roster:
        player_name = player_info["name"]
        puuid = player_info["puuid"]
        current_match: OngoingMatch | None = None

        try:
            current_match = await run_blocking(services.get_riot_client().get_current_match, puuid)
        except NoOngoingMatch:
            logger.debug("No ongoing match for %s", player_name)
        except RiotAPIError as e:
            logger.error("Riot API error for %s: %s", player_name, e)
            continue  # unknown state: do not mistake a failed call for the end of the game
        except Exception as e:
            logger.error("Error checking match for %s: %s", player_name, e, exc_info=True)
            continue

        if current_match:
            if puuid not in ongoing_matches:
                ongoing_matches[puuid] = current_match["gameId"] if current_match["gameType"] in GAME_TYPE_MESSAGES else 0
                new_games.setdefault(current_match["gameId"], []).append((player_info, current_match))
        elif puuid in ongoing_matches:
            match_id = ongoing_matches.pop(puuid)
            if match_id != 0:
                pending_recaps.setdefault(match_id, []).append(player_info)

    for game_id, entries in new_games.items():
        await channel.send(generate_group_in_game_message(entries))
        logger.info("Sent in-game notification for %s (gameId: %s)", ", ".join(p["name"] for p, _ in entries), game_id)
        for player_info, match in entries:
            if match["gameType"] == RANKED_QUEUE:
                fetched, rank = await _fetch_rank(player_info)
                if fetched:
                    rank_snapshots[player_info["puuid"]] = rank

    # A match is recapped once none of the tracked players is still in it.
    still_running = set(ongoing_matches.values())
    finished = [game_id for game_id in pending_recaps if game_id not in still_running]
    if not finished:
        return

    await asyncio.sleep(POST_MATCH_SETTLE_SECONDS)  # Wait for match data to be available
    for game_id in finished:
        players = pending_recaps.pop(game_id)
        names = ", ".join(p["name"] for p in players)
        try:
            last_match_id = await run_blocking(services.get_riot_client().get_last_match_id, players[0]["puuid"])
            match_data = await run_blocking(services.get_riot_client().get_match_data, last_match_id)
            rank_changes = await _rank_changes(players, match_data)
            message, embed = generate_group_match_info_response(players, match_data, rank_changes)
            await channel.send(content=message, embed=embed)
            logger.info("Sent post-match info for %s (lastMatchId: %s)", names, last_match_id)
        except Exception as e:
            logger.error("Error fetching post-match data for %s: %s", names, e, exc_info=True)
