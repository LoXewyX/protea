// Orb Drift audio layer.
//
// The engine renders raw notes and score tables; `music.p` owns the soundtrack
// composition. This module is the single catalog of what every effect sounds
// like and the only place that decides which track a scene requests. Swapping
// a sound here changes it everywhere the event is used.

use game::{App, set_music, set_music_from, set_music_volume, set_sfx_volume, stop_music};

// Score slots registered by music::install.
pub const {MUSIC_MENU: i64 = 0, MUSIC_COMBAT: i64 = 1, MUSIC_BOSS: i64 = 2};

// --- Scene flow --------------------------------------------------------------
pub const {
    RUN_START: i64 = 0,
    ROOM_ENTER: i64 = 1,
    WAVE_START: i64 = 2,
    ROOM_CLEAR: i64 = 3,
    GAME_OVER: i64 = 4,
    GAME_OVER_TITLE: i64 = 5,
    CHEST_OPEN: i64 = 6,
    CARD_RESET: i64 = 7
};

// --- UI ----------------------------------------------------------------------
pub const {
    UI_MOVE: i64 = 10,
    UI_HOVER: i64 = 11,
    UI_CLICK: i64 = 12,
    UI_BACK: i64 = 13,
    UI_DENY: i64 = 14,
    UI_CARD_PICK: i64 = 15,
    UI_CARD_REROLL: i64 = 16,
    UI_MENU_START: i64 = 17,
    UI_MENU_CODEX: i64 = 18,
    UI_MENU_OVER: i64 = 19,
    UI_FPS_CAP: i64 = 20,
    COIN: i64 = 21,
    SHOP_BUY: i64 = 22
};

// --- Player --------------------------------------------------------------
pub const {
    SONAR: i64 = 30,
    RELOAD_START: i64 = 31,
    RELOAD_DONE: i64 = 32,
    WEAPON_SWITCH: i64 = 33,
    SHOT_LIGHT: i64 = 34,
    SHOT_MEDIUM: i64 = 35,
    SHOT_HEAVY: i64 = 36,
    ENEMY_HURT: i64 = 37,
    ENEMY_DEATH: i64 = 38,
    SHIELD_BREAK: i64 = 39,
    HEART_HEAL: i64 = 40,
    ORB_HOVER: i64 = 41,
    PLAYER_HIT: i64 = 42,
    BEAM_HIT: i64 = 43,
    METEOR_HIT: i64 = 44,
    LASER_HIT: i64 = 45
};

// --- Enemy attacks -----------------------------------------------------------
pub const {
    MAGE_CAST: i64 = 50,
    MAGE_WARP: i64 = 51,
    CROSS_FIRE: i64 = 52,
    SNIPER_FIRE: i64 = 53,
    SPAWNER_SUMMON: i64 = 54,
    BEAM_CHARGE: i64 = 55,
    LASER_CHARGE: i64 = 56
};

// --- Boss --------------------------------------------------------------------
pub const {
    BOSS_RING: i64 = 60,
    BOSS_METEOR: i64 = 61,
    BOSS_SUMMON: i64 = 62,
    BOSS_LASER: i64 = 63,
    BOSS_COMBO: i64 = 64,
    BOSS_GUARD: i64 = 65,
    BOSS_SHIELD: i64 = 66
};

// A note is frequency in Hz, duration in ms and a 0..65535 volume.
pub type Tone {
    pub { frequency: f64, milliseconds: i64, volume: i64 },
}

fn tone(event: i64) -> Tone {
    match event {
        RUN_START => Tone { frequency: 660.0, milliseconds: 80, volume: 4200 },
        ROOM_ENTER => Tone { frequency: 520.0, milliseconds: 80, volume: 2800 },
        WAVE_START => Tone { frequency: 440.0, milliseconds: 110, volume: 2600 },
        ROOM_CLEAR => Tone { frequency: 880.0, milliseconds: 90, volume: 3000 },
        GAME_OVER => Tone { frequency: 200.0, milliseconds: 180, volume: 3600 },
        GAME_OVER_TITLE => Tone { frequency: 180.0, milliseconds: 140, volume: 4200 },
        CHEST_OPEN => Tone { frequency: 980.0, milliseconds: 90, volume: 3200 },
        CARD_RESET => Tone { frequency: 320.0, milliseconds: 90, volume: 2600 },
        UI_MOVE => Tone { frequency: 660.0, milliseconds: 30, volume: 2000 },
        UI_HOVER => Tone { frequency: 880.0, milliseconds: 24, volume: 1600 },
        UI_CLICK => Tone { frequency: 880.0, milliseconds: 20, volume: 1600 },
        UI_BACK => Tone { frequency: 280.0, milliseconds: 80, volume: 2200 },
        UI_DENY => Tone { frequency: 150.0, milliseconds: 140, volume: 2600 },
        UI_CARD_PICK => Tone { frequency: 1120.0, milliseconds: 90, volume: 3200 },
        UI_CARD_REROLL => Tone { frequency: 760.0, milliseconds: 70, volume: 3000 },
        UI_MENU_START => Tone { frequency: 520.0, milliseconds: 70, volume: 3600 },
        UI_MENU_CODEX => Tone { frequency: 760.0, milliseconds: 50, volume: 2400 },
        UI_MENU_OVER => Tone { frequency: 940.0, milliseconds: 22, volume: 1500 },
        UI_FPS_CAP => Tone { frequency: 880.0, milliseconds: 20, volume: 1600 },
        COIN => Tone { frequency: 1480.0, milliseconds: 38, volume: 2600 },
        SHOP_BUY => Tone { frequency: 990.0, milliseconds: 70, volume: 3200 },
        SONAR => Tone { frequency: 760.0, milliseconds: 80, volume: 3200 },
        RELOAD_START => Tone { frequency: 440.0, milliseconds: 50, volume: 2400 },
        RELOAD_DONE => Tone { frequency: 540.0, milliseconds: 40, volume: 2200 },
        WEAPON_SWITCH => Tone { frequency: 720.0, milliseconds: 24, volume: 1400 },
        SHOT_LIGHT => Tone { frequency: 980.0, milliseconds: 14, volume: 1200 },
        SHOT_MEDIUM => Tone { frequency: 700.0, milliseconds: 22, volume: 1800 },
        SHOT_HEAVY => Tone { frequency: 420.0, milliseconds: 34, volume: 2600 },
        ENEMY_HURT => Tone { frequency: 320.0, milliseconds: 26, volume: 1700 },
        ENEMY_DEATH => Tone { frequency: 150.0, milliseconds: 200, volume: 4200 },
        SHIELD_BREAK => Tone { frequency: 260.0, milliseconds: 60, volume: 2600 },
        HEART_HEAL => Tone { frequency: 1320.0, milliseconds: 90, volume: 3600 },
        ORB_HOVER => Tone { frequency: 1180.0, milliseconds: 18, volume: 900 },
        PLAYER_HIT => Tone { frequency: 220.0, milliseconds: 90, volume: 3600 },
        BEAM_HIT => Tone { frequency: 120.0, milliseconds: 100, volume: 3600 },
        METEOR_HIT => Tone { frequency: 120.0, milliseconds: 120, volume: 4200 },
        LASER_HIT => Tone { frequency: 90.0, milliseconds: 120, volume: 4200 },
        MAGE_CAST => Tone { frequency: 620.0, milliseconds: 50, volume: 2400 },
        MAGE_WARP => Tone { frequency: 300.0, milliseconds: 90, volume: 2200 },
        CROSS_FIRE => Tone { frequency: 300.0, milliseconds: 40, volume: 1800 },
        SNIPER_FIRE => Tone { frequency: 760.0, milliseconds: 30, volume: 2400 },
        SPAWNER_SUMMON => Tone { frequency: 220.0, milliseconds: 60, volume: 2200 },
        BEAM_CHARGE => Tone { frequency: 160.0, milliseconds: 60, volume: 2600 },
        LASER_CHARGE => Tone { frequency: 90.0, milliseconds: 140, volume: 4200 },
        BOSS_RING => Tone { frequency: 240.0, milliseconds: 90, volume: 2600 },
        BOSS_METEOR => Tone { frequency: 180.0, milliseconds: 60, volume: 2200 },
        BOSS_SUMMON => Tone { frequency: 360.0, milliseconds: 70, volume: 2400 },
        BOSS_LASER => Tone { frequency: 520.0, milliseconds: 60, volume: 2400 },
        BOSS_COMBO => Tone { frequency: 420.0, milliseconds: 80, volume: 2600 },
        BOSS_GUARD => Tone { frequency: 340.0, milliseconds: 70, volume: 2400 },
        BOSS_SHIELD => Tone { frequency: 300.0, milliseconds: 80, volume: 2400 },
        _ => Tone { frequency: 0.0, milliseconds: 0, volume: 0 },
    }
}
pub fn sfx(app: &mut App, event: i64) {
    let note: Tone = event |> tone();
    app.beep(note.frequency, note.milliseconds, note.volume);
}

// Short ascending arpeggios: one beep is the engine's unit, so a fanfare is a
// few queued notes. They play in order on the audio worker.
pub fn level_up(app: &mut App) {
    app.{
        660.0 |> beep(70, 3000),
        880.0 |> beep(70, 3200),
        1180.0 |> beep(140, 3600),
    }
}

pub fn card_acquired(app: &mut App) {
    app.{
        980.0 |> beep(55, 3200),
        1320.0 |> beep(95, 3400),
    }
}

// The ammo pickup climbs with the magazine, so it keeps a numeric pitch while
// still sharing the catalog's duration and volume.
pub fn ammo_pickup(app: &mut App, frequency: f64) {
    app.beep(frequency, 45, 3400);
}

// --- Music ------------------------------------------------------------------

pub fn menu_music(app: &mut App) {
    app |> set_music(MUSIC_MENU);
}

pub fn run_music(app: &mut App, boss: bool) {
    app |> set_music(if boss { MUSIC_BOSS } else { MUSIC_COMBAT });
}

pub fn apply_volumes(music: i64, sfx_level: i64) {
    music |> set_music_volume();
    sfx_level |> set_sfx_volume();
}

// Preview the track being edited, or silence the sequencer on STOP.
pub fn editor_music(app: &mut App, track: i64, playing: bool) {
    if playing {
        app |> set_music(track);
    } else {
        app |> stop_music();
    }
}

// Preview the edited track starting at a given step.
pub fn editor_music_from(app: &mut App, track: i64, step: i64) {
    app |> set_music_from(track, step);
}
