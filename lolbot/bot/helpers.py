import discord
from lolbot import services
from lolbot.api import RankEntry
from lolbot.settings import QUEUE_NAMES

RANKED_SOLO_QUEUE = 420
TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD", "DIAMOND"]
APEX_TIERS = ["MASTER", "GRANDMASTER", "CHALLENGER"]  # a single division, LP without a cap
DIVISIONS = ["IV", "III", "II", "I"]


def generate_kda_message(player_info, match_data) -> str:
    player = next(p for p in match_data["participants"] if p["puuid"] == player_info["puuid"])
    kda = (player["kills"] + player["assists"]) / (player["deaths"] or 1)
    win = player["win"]

    name = player_info["name"]
    if win:
        if kda > 5:
            return f"{name} a retourné l'équipe adverse avec un KDA aussi gros que son sexe\n"
        elif kda < 0.5:
            return f"{name} a gagné sa dernière game mais vu ses stats c'est pas graçe à lui, bref...\n"
        else:
            return f"{name} a gagné sa dernière game\n"
    else:
        if kda > 5:
            return f"{name} t'a perdu ta dernière game mais nonobstant tu restes le goat\n"
        elif kda < 0.5:
            return f"{name} essaie de mieux jouer la prochaine fois nan ? Histoire de pas faire perdre 40 min a tes mates ?\n"
        else:
            return f"{name} a perdu sa dernière game\n"


def _player_markers(player_infos) -> dict[str, str]:
    """Map each puuid to a marker: `*` for a lone player, else the shortest unique name prefix."""
    if len(player_infos) == 1:
        return {player_infos[0]["puuid"]: "*"}
    markers = {}
    for info in player_infos:
        name = info["name"].upper()
        length = 1
        while length < len(name) and any(
            other is not info and other["name"].upper().startswith(name[:length]) for other in player_infos
        ):
            length += 1
        markers[info["puuid"]] = name[:length]
    return markers


def _champion_name(participant) -> str:
    champion_id = participant.get("championId")
    if champion_id is None:
        return participant["champion"]
    return services.get_champions().get(champion_id, participant["champion"])


def _build_team_block(team, markers) -> str:
    width = max(len(m) for m in markers.values())
    header = f"{'':{width + 1}}{'Champion':<14} {'K/D/A':^9} {'CS':^6} {'Gold':^7}"
    separator = f"{'':{width + 1}}{'-'*14} {'-'*9} {'-'*6} {'-'*7}"
    lines = [header, separator]
    for p in team:
        marker = markers.get(p["puuid"], "")
        kda = f"{p['kills']}/{p['deaths']}/{p['assists']}"
        lines.append(f"{marker:<{width}} {_champion_name(p):<14} {kda:^9} {p['cs']:^6} {p['gold']:^7}")
    return "```\n" + "\n".join(lines) + "\n```"


def generate_group_match_embed(player_infos, match_data) -> discord.Embed:
    """Build the recap embed for one or several tracked players who shared the same game."""
    markers = _player_markers(player_infos)
    puuids = set(markers)
    participants = match_data["participants"]
    results = [next(p for p in participants if p["puuid"] == puuid)["win"] for puuid in puuids]

    queue_name = QUEUE_NAMES.get(match_data["gameType"], f"Queue {match_data['gameType']}")
    winners = [p for p in participants if p["win"]]
    losers = [p for p in participants if not p["win"]]

    if all(results):
        color = discord.Color.green()
    elif not any(results):
        color = discord.Color.red()
    else:
        color = discord.Color.gold()

    names = ", ".join(info["name"].capitalize() for info in player_infos)
    description = f"**{queue_name}** | **{match_data['duration']}**"
    if len(player_infos) > 1:
        legend = " · ".join(f"`{markers[info['puuid']]}` {info['name'].capitalize()}" for info in player_infos)
        description += f"\n{legend}"
    embed = discord.Embed(
        title=f"Dernier match de {names}",
        description=description,
        color=color,
    )
    embed.add_field(name="✅ Équipe gagnante", value=_build_team_block(winners, markers) or "Aucun", inline=False)
    embed.add_field(name="❌ Équipe perdante", value=_build_team_block(losers, markers) or "Aucun", inline=False)
    return embed


def generate_group_message(player_infos, match_data) -> str:
    """One line per tracked player saying whether they won or lost the shared game."""
    lines = ["Game terminée pour plusieurs joueurs :"]
    for info in player_infos:
        player = next(p for p in match_data["participants"] if p["puuid"] == info["puuid"])
        lines.append(f"✅ {info['name']} a gagné" if player["win"] else f"❌ {info['name']} a perdu")
    return "\n".join(lines)


def _rank_lines(player_infos, match_data, rank_changes) -> str:
    """Rank movements of the players of a ranked solo/duo game, one block per player."""
    if not rank_changes or match_data["gameType"] != RANKED_SOLO_QUEUE:
        return ""
    lines = [
        generate_rank_message(info, *rank_changes[info["puuid"]])
        for info in player_infos
        if info["puuid"] in rank_changes
    ]
    return "\n".join(line for line in lines if line)


def _with_rank(message: str, player_infos, match_data, rank_changes) -> str:
    ranks = _rank_lines(player_infos, match_data, rank_changes)
    return f"{message.rstrip()}\n{ranks}" if ranks else message


def generate_match_info_response(player_info, match_data, rank_changes=None) -> tuple[str, discord.Embed]:
    message = _with_rank(generate_kda_message(player_info, match_data), [player_info], match_data, rank_changes)
    return message, generate_group_match_embed([player_info], match_data)


def generate_group_match_info_response(player_infos, match_data, rank_changes=None) -> tuple[str, discord.Embed]:
    """A solo player keeps the detailed KDA message; several players share one summary.

    `rank_changes` maps a puuid to its (rank before, rank after) for ranked games.
    """
    if len(player_infos) == 1:
        return generate_match_info_response(player_infos[0], match_data, rank_changes)
    message = _with_rank(generate_group_message(player_infos, match_data), player_infos, match_data, rank_changes)
    return message, generate_group_match_embed(player_infos, match_data)


def _rank_label(entry: RankEntry) -> str:
    if entry["tier"] in APEX_TIERS:
        return entry["tier"]
    return f"{entry['tier']} {entry['division']}"


def _rank_index(entry: RankEntry) -> int:
    """Position on the ladder, one step per division (apex tiers count as one step each)."""
    if entry["tier"] in APEX_TIERS:
        return len(TIERS) * 4 + APEX_TIERS.index(entry["tier"])
    return TIERS.index(entry["tier"]) * 4 + DIVISIONS.index(entry["division"])


def _lp_change(before: RankEntry, after: RankEntry) -> int | None:
    """LP won (positive) or lost (negative); None when it cannot be told (e.g. Master -> Grandmaster)."""
    if before["tier"] in APEX_TIERS or after["tier"] in APEX_TIERS:
        return after["lp"] - before["lp"] if before["tier"] == after["tier"] else None
    return (_rank_index(after) - _rank_index(before)) * 100 + after["lp"] - before["lp"]


def generate_rank_message(player_info, before: RankEntry | None, after: RankEntry | None) -> str:
    """Describe the LP and rank movement of a player after a ranked game ("" when nothing to say)."""
    if after is None:
        return ""
    name = player_info["name"]
    new_rank = f"**{_rank_label(after)} {after['lp']} LP**"
    if before is None:
        return f"🏅 {name} est maintenant classé {new_rank}"

    change = _lp_change(before, after)
    if change is None:
        line = f"{name} : {_rank_label(before)} ➜ {new_rank}"
    else:
        icon = "📈" if change >= 0 else "📉"
        line = f"{icon} {name} : **{change:+d} LP** ➜ {new_rank}"

    old_index, new_index = _rank_index(before), _rank_index(after)
    if new_index > old_index:
        old_label, new_label = _rank_label(before), _rank_label(after)
        if before["tier"] != after["tier"]:
            line += (
                f"\n🚨🔥🚨 **PROMOTION DE OUF !!!** {name} passe de **{old_label}** à **{new_label}** 🚨🔥🚨"
                f"\n🎆 Un tout nouveau rang, {name} est une machine, tout le monde se met à genoux ! 🎆"
            )
        else:
            line += f"\n🎉 **RANK UP !** {name} passe de **{old_label}** à **{new_label}** 🎉"
    elif new_index < old_index:
        line += f"\n💀 {name} descend de **{_rank_label(before)}** à **{_rank_label(after)}**..."
    return line
