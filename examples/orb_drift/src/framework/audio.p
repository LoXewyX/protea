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
    pub { freq: f64, ms: i64, vol: i64 },
}

fn tone(event: i64) -> Tone {
    match event {
        RUN_START => Tone { freq: 660.0, ms: 80, vol: 4200 },
        ROOM_ENTER => Tone { freq: 520.0, ms: 80, vol: 2800 },
        WAVE_START => Tone { freq: 440.0, ms: 110, vol: 2600 },
        ROOM_CLEAR => Tone { freq: 880.0, ms: 90, vol: 3000 },
        GAME_OVER => Tone { freq: 200.0, ms: 180, vol: 3600 },
        GAME_OVER_TITLE => Tone { freq: 180.0, ms: 140, vol: 4200 },
        CHEST_OPEN => Tone { freq: 980.0, ms: 90, vol: 3200 },
        CARD_RESET => Tone { freq: 320.0, ms: 90, vol: 2600 },
        UI_MOVE => Tone { freq: 660.0, ms: 30, vol: 2000 },
        UI_HOVER => Tone { freq: 880.0, ms: 24, vol: 1600 },
        UI_CLICK => Tone { freq: 880.0, ms: 20, vol: 1600 },
        UI_BACK => Tone { freq: 280.0, ms: 80, vol: 2200 },
        UI_DENY => Tone { freq: 150.0, ms: 140, vol: 2600 },
        UI_CARD_PICK => Tone { freq: 1120.0, ms: 90, vol: 3200 },
        UI_CARD_REROLL => Tone { freq: 760.0, ms: 70, vol: 3000 },
        UI_MENU_START => Tone { freq: 520.0, ms: 70, vol: 3600 },
        UI_MENU_CODEX => Tone { freq: 760.0, ms: 50, vol: 2400 },
        UI_MENU_OVER => Tone { freq: 940.0, ms: 22, vol: 1500 },
        UI_FPS_CAP => Tone { freq: 880.0, ms: 20, vol: 1600 },
        COIN => Tone { freq: 1480.0, ms: 38, vol: 2600 },
        SHOP_BUY => Tone { freq: 990.0, ms: 70, vol: 3200 },
        SONAR => Tone { freq: 760.0, ms: 80, vol: 3200 },
        RELOAD_START => Tone { freq: 440.0, ms: 50, vol: 2400 },
        RELOAD_DONE => Tone { freq: 540.0, ms: 40, vol: 2200 },
        WEAPON_SWITCH => Tone { freq: 720.0, ms: 24, vol: 1400 },
        SHOT_LIGHT => Tone { freq: 980.0, ms: 14, vol: 1200 },
        SHOT_MEDIUM => Tone { freq: 700.0, ms: 22, vol: 1800 },
        SHOT_HEAVY => Tone { freq: 420.0, ms: 34, vol: 2600 },
        ENEMY_HURT => Tone { freq: 320.0, ms: 26, vol: 1700 },
        ENEMY_DEATH => Tone { freq: 150.0, ms: 200, vol: 4200 },
        SHIELD_BREAK => Tone { freq: 260.0, ms: 60, vol: 2600 },
        HEART_HEAL => Tone { freq: 1320.0, ms: 90, vol: 3600 },
        ORB_HOVER => Tone { freq: 1180.0, ms: 18, vol: 900 },
        PLAYER_HIT => Tone { freq: 220.0, ms: 90, vol: 3600 },
        BEAM_HIT => Tone { freq: 120.0, ms: 100, vol: 3600 },
        METEOR_HIT => Tone { freq: 120.0, ms: 120, vol: 4200 },
        LASER_HIT => Tone { freq: 90.0, ms: 120, vol: 4200 },
        MAGE_CAST => Tone { freq: 620.0, ms: 50, vol: 2400 },
        MAGE_WARP => Tone { freq: 300.0, ms: 90, vol: 2200 },
        CROSS_FIRE => Tone { freq: 300.0, ms: 40, vol: 1800 },
        SNIPER_FIRE => Tone { freq: 760.0, ms: 30, vol: 2400 },
        SPAWNER_SUMMON => Tone { freq: 220.0, ms: 60, vol: 2200 },
        BEAM_CHARGE => Tone { freq: 160.0, ms: 60, vol: 2600 },
        LASER_CHARGE => Tone { freq: 90.0, ms: 140, vol: 4200 },
        BOSS_RING => Tone { freq: 240.0, ms: 90, vol: 2600 },
        BOSS_METEOR => Tone { freq: 180.0, ms: 60, vol: 2200 },
        BOSS_SUMMON => Tone { freq: 360.0, ms: 70, vol: 2400 },
        BOSS_LASER => Tone { freq: 520.0, ms: 60, vol: 2400 },
        BOSS_COMBO => Tone { freq: 420.0, ms: 80, vol: 2600 },
        BOSS_GUARD => Tone { freq: 340.0, ms: 70, vol: 2400 },
        BOSS_SHIELD => Tone { freq: 300.0, ms: 80, vol: 2400 },
        _ => Tone { freq: 0.0, ms: 0, vol: 0 },
    }
}
pub fn sfx(app: &mut App, event: i64) {
    let note: Tone = tone(event);
    app.beep(note.freq, note.ms, note.vol);
}

// Short ascending arpeggios: one beep is the engine's unit, so a fanfare is a
// few queued notes. They play in order on the audio worker.
pub fn level_up(app: &mut App) {
    app.{
        beep(660.0, 70, 3000),
        beep(880.0, 70, 3200),
        beep(1180.0, 140, 3600),
    }
}

pub fn card_acquired(app: &mut App) {
    app.{
        beep(980.0, 55, 3200),
        beep(1320.0, 95, 3400),
    }
}

// The ammo pickup climbs with the magazine, so it keeps a numeric pitch while
// still sharing the catalog's duration and volume.
pub fn ammo_pickup(app: &mut App, frequency: f64) {
    app.beep(frequency, 45, 3400);
}

// --- Music ------------------------------------------------------------------

pub fn menu_music(app: &mut App) {
    set_music(app, MUSIC_MENU);
}

pub fn run_music(app: &mut App, boss: bool) {
    set_music(app, if boss { MUSIC_BOSS } else { MUSIC_COMBAT });
}

pub fn apply_volumes(music: i64, sfx_level: i64) {
    set_music_volume(music);
    set_sfx_volume(sfx_level);
}

// Preview the track being edited, or silence the sequencer on STOP.
pub fn editor_music(app: &mut App, track: i64, playing: bool) {
    if playing {
        set_music(app, track);
    } else {
        stop_music(app);
    }
}

// Preview the edited track starting at a given step.
pub fn editor_music_from(app: &mut App, track: i64, step: i64) {
    set_music_from(app, track, step);
}
