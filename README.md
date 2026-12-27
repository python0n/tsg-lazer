# tsg-lazer

Gateway between osu!lazer and [our bancho.py-ex](https://github.com/python0n/bancho.py-ex), the osu! server behind
[taksiegra](https://osu.taksiegra.ovh). It speaks the lazer API and hubs to the [TSG Lazer client](https://github.com/python0n/osu/tree/tsg) and takes
everything from bancho, so players have one account, one profile and one ranking for stable and lazer.

It is not a server of its own: without bancho it does nothing, and the official osu! client does not connect to it.

## How it works

```
TSG Lazer  --->  tsg-lazer (FastAPI)  --->  bancho.py-ex  --->  MySQL, Redis
                       |
                       +--->  tsg-lazer-rules (.NET)
```

- **`app/`** (Python, FastAPI): OAuth login, REST API v2 and the SignalR hubs (`/spectator`, `/metadata`,
  `/multiplayer`).
  Its own database holds only tokens and settings of the client. Accounts, scores, friends, blocks, clans, comments,
  favourites, medals and map statuses are read from and written to bancho through `/v1/lazer/*`.
- **`rules/`** (C#, the osu.Game packages from NuGet): counts a play again from its replay with the score formula of
  stable, decides which mods count and builds the `.osr` file.

### Scores
- The replay comes through the spectator hub during the play. Without a complete one the score is refused.
- Score, accuracy, combo and grade are counted from the judgements like in stable, so both clients share a leaderboard.
- Every mod that can be played is saved. Ranked are the mods of stable, the ones ranked officially and any speed of
  DT, NC, HT and DC. The rest is kept without pp.
- Relax and Autopilot go to their own modes. Plays with the cheat mods of the TSG client go to modes 12-18.
- When bancho restarts, a finished play waits for it (up to a minute) and is sent again. The same replay is never saved
  twice.
- The play is checked against the real time that passed, the map and the mods of the replay.

### Players
- One list of online players with stable: every few seconds the gateway tells bancho who is here and gets back who
  is there.
- Profiles with rank history, medals, badges, banners and clans, search, friends and blocks, comments, map tags,
  reports, screenshots and error reports.

### Maps
- Statuses come from bancho, descriptions from mirrors, including the maps uploaded to our server (BSS).
- Maps from the editor of lazer go to the same place as those sent from stable.

### Live
- Chat: channels and messages are in bancho, which tells the gateway at once what is new.
- Spectating works between both clients: frames are translated from one format to the other.
- Multiplayer rooms are of two kinds. Shared ones (`app/services/shared_rooms.py`) are matches of bancho: players of
  stable and lazer sit in them together, and bancho decides about everything. The others (`app/services/rooms.py`) are
  only for lazer and live in memory, with everything lazer has. Plays from both are saved like any other.

### TSG!tilt and the training center
- `app/services/tilt`: duels in progress, their rules and cards, and what both players see. Maps for a duel, the level of
  players and finished duels are in bancho.
- `app/api/v2/training.py`: numbers from the replays of a player, the plan for today and practice maps, passed between
  the client and bancho.
- Rankings of the current and past seasons of TSG!cheat and TSG!tilt come from bancho too.
- An opponent from the server, tsgsama, can come when nobody else does. She is not a part of this repository: she plays only
  on taksiegra and for now there are no plans to publish her.

### Videos of replays
- `app/api/v2/look.py`: the skin and settings a player sends from the game, so that videos of their replays look like it.
  They are only kept in `data/render` for the service which records the videos, which is not a part of this repository.

## Running

Docker Compose builds and starts both parts and a small MySQL and Redis:

```bash
cp .env.example .env   # fill it in
docker compose up -d --build
```

| Setting | What it does |
| --- | --- |
| `SECRET_KEY` | signs login tokens, `openssl rand -hex 32` |
| `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET` | must match the client |
| `BANCHO_URL` | address of bancho inside the Docker network |
| `BANCHO_API_HOST` | host name of its API, e.g. `api.example.com` |
| `BANCHO_LAZER_KEY` | the same value as `LAZER_API_KEY` in bancho |
| `SCORES_ENABLED` | saving scores; bancho needs `LAZER_SCORES=True` too |
| `SCORES_TEST` | count everything but save nothing, the player gets the result as a message |
| `SITE_URL`, `PUBLIC_URL`, `AVATAR_BASE_URL`, `MAP_DOWNLOAD_URL` | public addresses given to the client |

Put it behind a reverse proxy with TLS and WebSocket support.

## Development

```bash
pip install -e ".[dev]"
pytest
ruff check app tests
```

`rules/` is built by its own `Dockerfile`; `dotnet run -- check-packets <folder> <maps>` compares the formula with
scores from stable.

## License and credits

MIT, see [LICENSE](/LICENSE). Started as a fork of [akatsuki-lazer](https://github.com/osuAkatsuki/akatsuki-lazer)
(py-lazer-server) by cmyui and the osu!Akatsuki team, now developed on its own.
The rules engine uses [osu!](https://github.com/ppy/osu) by ppy (MIT).

Maintained by [python0n](https://github.com/python0n).
