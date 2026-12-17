# Orb Drift architecture

Orb Drift is split into small, one-purpose modules. The entry point only wires
the frame loop; every rule, sound and pixel lives in a layer with a single
direction of dependency.

```
main.p
  ├─ music.p (score tables, registered once)
  └─ ui/screens.p ──► sim/combat.p ──► sim/round.p ──► sim/session.p ──► sim/spawn.p
        │                 │                │                 │
        │                 └──► sim/cards.p │                 └──► core.p
        │                                  └──────────────────────► core.p
        └─ framework/ui.p, framework/audio.p

sim/render.p ──► ui/screens.p, ui/hud.p, framework/ui.p, sim/round.p, core.p
ui/hud.p     ──► framework/ui.p, core.p
```

## Layers

| Path | Responsibility | May import |
| --- | --- | --- |
| `src/main.p` | Boot, score buffers, world literal, frame loop, scene dispatch. | everything below |
| `src/music.p` | Original soundtrack: phrase banks, form, chords and layer masks. | engine audio only |
| `src/core.p` | Data model (`World`), tuning constants, pure rules (weapons, cards, map, ammo). | std only |
| `src/framework/audio.p` | The only place that knows effect frequencies and scene track selection. | engine + core-free |
| `src/framework/ui.p` | Reusable widgets: stars, hearts, volume row, stat cells, icons. | engine, std |
| `src/ui/hud.p` | In-run HUD: hearts, sonar, live stats, weapon cells. | framework/ui, core |
| `src/ui/screens.p` | Menu, pause, victory, codex, card offer and shop counter. | framework, sim/cards, sim/shop, sim/session |
| `src/sim/spawn.p` | Spawn points, wave composition and enemy setup. | core, framework/audio |
| `src/sim/session.p` | Run start, room transitions, doors and sonar pulse. | core, spawn, audio |
| `src/sim/combat.p` | Per-frame simulation: player, enemies, boss, hazards, bullets. | core, spawn, session, round, audio |
| `src/sim/round.p` | Wave/round bookkeeping, pickups and loot summary. | core, session, audio |
| `src/sim/cards.p` | Card catalog, offer layout, card icons and purchases. | core, framework/ui |
| `src/sim/shop.p` | Shop stock, buy/sell prices and shopkeeper dialogue. | core, sim/cards |
| `src/sim/render.p` | Play-scene rendering: entities, minimap, doors, chest, shop. | hud, screens, cards, round |

Two rules keep the graph acyclic:

1. `core.p` never imports a game module. If a helper needs `World`, it belongs
   in `core.p` only when it is a pure rule.
2. Presentation imports simulation, never the other way around. `draw_play`
   may call `draw_pause_menu`; `update_play` never calls a `draw_*` function.

## Conventions

- **Audio is semantic.** Game code calls `audio::sfx(app, audio::PLAYER_HIT)`;
  never `app.beep(220.0, 90, 3600)`. Adding a sound means adding one event and
  one branch in `framework/audio.p`, so changing a note changes it everywhere.
- **Music is a project score.** `music.p` owns the leitmotif, 16-section form,
  chords and layer masks; `framework/audio.p` only selects menu/combat/boss.
  The engine is song-agnostic: no built-in loops live in chiptune, and projects
  register their scores by track id (0..15).
- **Small signatures.** New functions should stay at six parameters or fewer.
  When more state is needed, pass `&World`/`&mut World` instead of another
  scalar argument.
- **No shadowing.** A local never reuses the name of a parameter, constant or
  outer local.
- **Feature modules expose intent.** A module marks only the functions other
  layers call as `pub`; helpers stay private. Constants shared by two layers
  move to `core.p`.
- **One responsibility per file.** If a file starts mixing simulation and
  drawing, create a sibling module instead of adding another branch.

## Adding content

- **A card:** add the id handling in `sim/cards.p` (title, description, cost,
  icon, `choose_card`) and the effect in `core.p::apply_card`.
- **An enemy:** add its `KIND_*` constant and stats in `core.p`, then its
  spawn/attack branch in `sim/spawn.p` and `sim/combat.p`.
- **A sound:** add `pub const NAME` and its tone in `framework/audio.p`, then
  call `audio::sfx`.
- **A musical phrase:** add 16 steps to `LEAD_BANK`/`BASS_BANK` in `music.p`,
  then reference its index from a track form.
- **A screen:** add its `SCENE_*` constant in `core.p`, its draw function in
  `ui/screens.p`, and one dispatch branch in `main.p`.

## Build

```
cd examples/orb_drift
../../.venv/bin/python ../../protea.py check
../../.venv/bin/python ../../protea.py build --force
../../.venv/bin/python ../../protea.py build --release --force
```

Binaries land in `target/dev/orb_drift` and `target/release/orb_drift`.
