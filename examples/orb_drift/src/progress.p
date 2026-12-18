// Persistent progress for Orb Drift, stored with std::bincode.
//
// The file is a binary record with the best score, runs, victories and the
// current run snapshot: time, kills, level, cards, gear and weapon stats.
// Missing or incompatible files load as a fresh profile.

use std::{array, bincode, fs, io};

use orb_drift::core::{PLAYER_LIVES, World};

pub const {PROGRESS_VERSION: u32 = 2, MAX_SAVED_CARDS: i64 = 12};

@derive(Bincode)
pub type Progress {
    pub {
        version: u32,
        best_time: f64,
        best_kills: u64,
        runs: u64,
        victories: u64,
        survived: f64,
        kills: u64,
        run_active: bool,
        level: u64,
        xp: u64,
        xp_next: u64,
        coins: u64,
        max_lives: u64,
        owned_count: u64,
        card0: u64,
        card1: u64,
        card2: u64,
        card3: u64,
        card4: u64,
        card5: u64,
        card6: u64,
        card7: u64,
        card8: u64,
        card9: u64,
        card10: u64,
        card11: u64,
        damage_bonus: u64,
        bullet_size_bonus: u64,
        pierce_bonus: u64,
        bullet_speed_bonus: f64,
        range_bonus: f64,
        move_bonus: f64,
        invuln_bonus: f64,
        sonar_reduction: f64,
        wrap_bullets: bool,
        double_shot: bool,
        homing: bool,
        magnet: bool,
        shock_weapon: bool,
        mag0: u64,
        mag1: u64,
        mag2: u64,
        mag_size0: u64,
        mag_size1: u64,
        mag_size2: u64,
        reserve0: u64,
        reserve1: u64,
        reserve2: u64,
        music_volume: u64,
        sfx_volume: u64,
        music_muted: bool,
        sfx_muted: bool,
    },
}

pub fn progress_path() -> &str {
    "orb_drift_progress.bin"
}

pub fn default_progress() -> Progress {
    ret Progress {
        version: PROGRESS_VERSION,
        best_time: 0.0,
        best_kills: 0,
        runs: 0,
        victories: 0,
        survived: 0.0,
        kills: 0,
        run_active: false,
        level: 0,
        xp: 0,
        xp_next: 0,
        coins: 0,
        max_lives: 0,
        owned_count: 0,
        card0: 0,
        card1: 0,
        card2: 0,
        card3: 0,
        card4: 0,
        card5: 0,
        card6: 0,
        card7: 0,
        card8: 0,
        card9: 0,
        card10: 0,
        card11: 0,
        damage_bonus: 0,
        bullet_size_bonus: 0,
        pierce_bonus: 0,
        bullet_speed_bonus: 0.0,
        range_bonus: 0.0,
        move_bonus: 0.0,
        invuln_bonus: 0.0,
        sonar_reduction: 0.0,
        wrap_bullets: false,
        double_shot: false,
        homing: false,
        magnet: false,
        shock_weapon: false,
        mag0: 0,
        mag1: 0,
        mag2: 0,
        mag_size0: 0,
        mag_size1: 0,
        mag_size2: 0,
        reserve0: 0,
        reserve1: 0,
        reserve2: 0,
        music_volume: 0,
        sfx_volume: 0,
        music_muted: false,
        sfx_muted: false,
    };
}

pub fn progress_record(best_time: f64, runs: u64, victories: u64) -> Progress {
    var value: Progress = default_progress();
    value.best_time = best_time;
    value.runs = runs;
    value.victories = victories;
    value
}

fn card_at(w: &World, index: i64) -> u64 {
    var value: i64 = 0;
    if index >= 0 && index < w.owned_count && index < MAX_SAVED_CARDS {
        value = w.owned_cards[index]
    }
    value as u64
}

// Snapshot the live run into the binary record.
pub fn progress_from_world(w: &World) -> Progress {
    var value: Progress = default_progress();
    value.best_time = w.best;
    value.best_kills = w.best_kills as u64;
    value.runs = w.runs as u64;
    value.victories = w.wins as u64;
    value.survived = w.survived;
    value.kills = w.kills as u64;
    value.run_active = w.run_active;
    value.level = w.level as u64;
    value.xp = w.xp as u64;
    value.xp_next = w.xp_next as u64;
    value.coins = w.coins as u64;
    value.max_lives = w.max_lives as u64;
    value.owned_count = w.owned_count as u64;
    value.card0 = card_at(w, 0);
    value.card1 = card_at(w, 1);
    value.card2 = card_at(w, 2);
    value.card3 = card_at(w, 3);
    value.card4 = card_at(w, 4);
    value.card5 = card_at(w, 5);
    value.card6 = card_at(w, 6);
    value.card7 = card_at(w, 7);
    value.card8 = card_at(w, 8);
    value.card9 = card_at(w, 9);
    value.card10 = card_at(w, 10);
    value.card11 = card_at(w, 11);
    value.damage_bonus = w.damage_bonus as u64;
    value.bullet_size_bonus = w.bullet_size_bonus as u64;
    value.pierce_bonus = w.pierce_bonus as u64;
    value.bullet_speed_bonus = w.bullet_speed_bonus;
    value.range_bonus = w.range_bonus;
    value.move_bonus = w.move_bonus;
    value.invuln_bonus = w.invuln_bonus;
    value.sonar_reduction = w.sonar_reduction;
    value.wrap_bullets = w.wrap_bullets;
    value.double_shot = w.double_shot;
    value.homing = w.homing;
    value.magnet = w.magnet;
    value.shock_weapon = w.shock_weapon;
    value.mag0 = w.mag[0] as u64;
    value.mag1 = w.mag[1] as u64;
    value.mag2 = w.mag[2] as u64;
    value.mag_size0 = w.mag_size[0] as u64;
    value.mag_size1 = w.mag_size[1] as u64;
    value.mag_size2 = w.mag_size[2] as u64;
    value.reserve0 = w.reserve[0] as u64;
    value.reserve1 = w.reserve[1] as u64;
    value.reserve2 = w.reserve[2] as u64;
    value.music_volume = w.music_volume as u64;
    value.sfx_volume = w.sfx_volume as u64;
    value.music_muted = w.music_muted;
    value.sfx_muted = w.sfx_muted;
    value
}

fn saved_card(value: u64) -> i64 {
    value as i64
}

// Restore the saved snapshot into the world. The build and run counters wait
// for the first start_run so a resumed game keeps cards, items and level.
pub fn apply_progress(w: &mut World, p: &Progress) {
    w.best = p.best_time;
    w.best_kills = p.best_kills as i64;
    w.runs = p.runs as i64;
    w.wins = p.victories as i64;
    w.survived = p.survived;
    w.kills = p.kills as i64;
    w.run_active = p.run_active;
    w.level = p.level as i64;
    w.xp = p.xp as i64;
    w.xp_next = p.xp_next as i64;
    w.coins = p.coins as i64;
    w.max_lives = if p.max_lives > 0 { p.max_lives as i64 } else { PLAYER_LIVES };
    w.lives = w.max_lives;
    w.owned_count = if p.owned_count as i64 > MAX_SAVED_CARDS { MAX_SAVED_CARDS } else { p.owned_count as i64 };
    var index: i64 = 0;
    while index < MAX_SAVED_CARDS {
        let value: i64 = match index {
            0 => saved_card(p.card0),
            1 => saved_card(p.card1),
            2 => saved_card(p.card2),
            3 => saved_card(p.card3),
            4 => saved_card(p.card4),
            5 => saved_card(p.card5),
            6 => saved_card(p.card6),
            7 => saved_card(p.card7),
            8 => saved_card(p.card8),
            9 => saved_card(p.card9),
            10 => saved_card(p.card10),
            _ => saved_card(p.card11),
        };
        w.owned_cards[index] = value;
        index += 1;
    }
    w.damage_bonus = p.damage_bonus as i64;
    w.bullet_size_bonus = p.bullet_size_bonus as i64;
    w.pierce_bonus = p.pierce_bonus as i64;
    w.bullet_speed_bonus = p.bullet_speed_bonus;
    w.range_bonus = p.range_bonus;
    w.move_bonus = p.move_bonus;
    w.invuln_bonus = p.invuln_bonus;
    w.sonar_reduction = p.sonar_reduction;
    w.wrap_bullets = p.wrap_bullets;
    w.double_shot = p.double_shot;
    w.homing = p.homing;
    w.magnet = p.magnet;
    w.shock_weapon = p.shock_weapon;
    w.mag[0] = p.mag0 as i64;
    w.mag[1] = p.mag1 as i64;
    w.mag[2] = p.mag2 as i64;
    w.mag_size[0] = p.mag_size0 as i64;
    w.mag_size[1] = p.mag_size1 as i64;
    w.mag_size[2] = p.mag_size2 as i64;
    w.reserve[0] = p.reserve0 as i64;
    w.reserve[1] = p.reserve1 as i64;
    w.reserve[2] = p.reserve2 as i64;
    w.music_volume = p.music_volume as i64;
    w.sfx_volume = p.sfx_volume as i64;
    w.music_muted = p.music_muted;
    w.sfx_muted = p.sfx_muted;
    w.resume_pending = p.run_active;
}

@unsafe
pub fn load_progress() -> Progress {
    let path: &str = progress_path();
    if !(fs::exists(path)) {
        ret default_progress()
    }
    let raw: i8[] = io::read_file(path);
    if raw.len() <= 0 {
        raw.free();
        ret default_progress();
    }
    // Raw bytes: read through a pointer, because i8[] indexing decodes UTF-8.
    var {bytes: u8[] = array::new<u8>(raw.len()), index: i64 = 0};
    let base: *i8 = &raw raw[0];
    while index < raw.len() {
        var byte: i64 = base[index] as i64;
        if byte < 0 {
            byte += 256
        }
        let _ = bytes.push(byte as u8);
        index += 1;
    }
    raw.free();
    var loaded: Progress = default_progress();
    let failure: error? = loaded.from_bytes(&bytes);
    bytes.free();
    if failure != null || loaded.version != PROGRESS_VERSION {
        ret default_progress()
    }
    loaded
}

pub fn save_progress(value: &Progress) -> error? {
    let {bytes: u8[] = value.to_bytes(), path: &str = progress_path()};
    let written, failure = io::write_file_slice(path, as_slice(&bytes));
    bytes.free();
    if failure != null {
        ret failure
    }
    if written < 0 {
        ret error("progress: write failed")
    }
}

pub fn load_into(w: &mut World) {
    let saved: Progress = load_progress();
    apply_progress(w, &saved);
}

pub fn save_from(w: &World) -> error? {
    let saved: Progress = progress_from_world(w);
    save_progress(&saved)
}
