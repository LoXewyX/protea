// Shared rules, tuning values and small pure helpers for Orb Drift.

use std::{gfx::rgb, math::sqrt, random};

pub const {
    PARTICLE_COUNT: i64 = 56,
    BULLET_COUNT: i64 = 64,
    EBULLET_COUNT: i64 = 96,
    ENEMY_COUNT: i64 = 16,
    MAX_WAVES: i64 = 10,
    BOSS_WAVE: i64 = 10,
    PLAYER_LIVES: i64 = 3,
    MAX_LIVES: i64 = 5,
    METEOR_COUNT: i64 = 6,
    WALL_COUNT: i64 = 8,
    SONAR_COOLDOWN: f64 = 5.0,
    RELOAD_TIME: f64 = 0.85,
    MAP_SIZE: i64 = 5,
    WIDTH: i64 = 960,
    HEIGHT: i64 = 640,
    ROOM_WALL: i64 = 32,
    DOOR_SPAN: i64 = 128,
    DOOR_OPEN_TIME: f64 = 0.35
};
// UI scenes that live outside the engine's menu/play/over trio.
pub const {SCENE_CODEX: i64 = 4, SCENE_MUSIC: i64 = 5};
// Invulnerability granted by a hit, plus a bonus that cards can add.
pub const INVULNERABLE_TIME: f64 = 1.2;
// Hold time before R restarts a run from the play or card screen.
pub const {
    RESET_HOLD_TIME: f64 = 2.0,
    ROOM_NONE: i64 = 0,
    ROOM_NORMAL: i64 = 1,
    ROOM_START: i64 = 2,
    ROOM_ARTILLERY: i64 = 3,
    ROOM_BOSS: i64 = 4,
    ROOM_SHOP: i64 = 5
};
// The counter is the shopkeeper's stall: three gear wares and three cards.
pub const SHOP_WARES: i64 = 6;
// Reach around the counter within which E opens the shop overlay.
pub const {
    SHOP_REACH: f64 = 82.0,
    SONAR_RADIUS: f64 = 120.0,
    PUSH_TIME: f64 = 0.36,
    SHOP_COUNTER_CENTER: f64 = 140.0,
    SHOP_COUNTER_THICK: f64 = 44.0
};
// Camera pan duration between rooms in seconds.
pub const {
    ROOM_TRANSITION_TIME: f64 = 0.32,
    ORB_MIN_GAP: f64 = 56.0,
    PREPARE_TIME: f64 = 3.0,
    ORB_COUNT: i64 = 16,
    STAR_COUNT: i64 = 70,
    PLAYER_SPEED: f64 = 285.0
};
// Reward cards are grouped in five qualities. Level rewards roll from the
// common and rare tiers; chests and the shop's third card use the high tiers.
pub const {
    CARD_COUNT: i64 = 16,
    RARITY_COMMON: i64 = 0,
    RARITY_RARE: i64 = 1,
    RARITY_EPIC: i64 = 2,
    RARITY_LEGENDARY: i64 = 3,
    RARITY_MYTHIC: i64 = 4
};
// The mythic card is paid for with two heart containers instead of ammo.
pub const MYTHIC_LIFE_COST: i64 = 2;
// First level-up needs this much XP; each level raises the bar by LEVEL_XP_STEP.
pub const {LEVEL_XP_BASE: i64 = 40, LEVEL_XP_STEP: i64 = 25};
// Magnet Coil pulls drops and hearts toward the player inside this range.
pub const {MAGNET_RANGE: f64 = 190.0, MAGNET_SPEED: f64 = 340.0};
// Arc Coil: the primary shot charges an enemy, and a charged enemy jumps to
// nearby ones. Charge lasts a few tenths of a second so the chain is readable.
pub const {
    SHOCK_RANGE: f64 = 118.0,
    SHOCK_CHARGE_TIME: f64 = 0.32,
    SHOCK_CHAIN_DAMAGE: i64 = 5,
    WALL_HEALTH: i64 = 8,
    WALL_RADIUS: i64 = 13,
    WALL_ORBIT: f64 = 58.0
};

pub const {
    KIND_SHOOTER: i64 = 0,
    KIND_SPLITTER: i64 = 1,
    KIND_SUICIDE: i64 = 2,
    KIND_BOSS: i64 = 3
};
// The rest of the roster: a melee rusher, a four-way shooter, a summoner, a
// long-range sniper, a fragile pack runner, a beam caster, a teleporting mage
// and an optional fast harasser.
pub const {
    KIND_CHARGER: i64 = 4,
    KIND_CROSS: i64 = 5,
    KIND_SPAWNER: i64 = 6,
    KIND_SNIPER: i64 = 7,
    KIND_PACK: i64 = 8,
    KIND_BEAM: i64 = 9,
    KIND_MAGE: i64 = 10,
    KIND_WISP: i64 = 11,
    LASER_COUNT: i64 = 3
};

// rgb(196, 110, 255), rgb(58, 24, 86), rgb(255, 110, 200), rgb(255, 180, 70)
// and rgb(255, 120, 190); constants need literal values.
pub const {
    ENEMY_COLOR: u32 = 12873471,
    ENEMY_DARK: u32 = 3807318,
    SPLITTER_COLOR: u32 = 16740296,
    SUICIDE_COLOR: u32 = 16757830,
    EBULLET_COLOR: u32 = 16742590
};

pub type World {
    pub {
        rng: u64,
        best: f64,
        best_kills: i64,
        survived: f64,
        kills: i64,
        run_active: bool,
        fps_smooth: f64,
        player_x: f64,
        player_y: f64,
        velocity_x: f64,
        velocity_y: f64,
        lives: i64,
        // Coins picked up this run; the pause-menu shop spends them.
        coins: i64,
        invulnerable: f64,
        paused: bool,
        over_reason: i64,
        cooldown: f64,
        pulse_x: f64,
        pulse_y: f64,
        pulse_life: f64,
        hover_orb: i64,
        menu_hot: i64,
        // Keyboard focus in the main menu (0 start, 1 cards, 2 quit).
        menu_focus: i64,
        fire_cooldown: f64,
        weapon: i64,
        wave: i64,
        wave_prep: f64,
        wave_active: bool,
        heart_active: bool,
        heart_x: f64,
        heart_y: f64,
        boss_slot: i64,
        boss_ability: f64,
        boss_step: i64,
        laser_phase: i64[],
        laser_timer: f64[],
        laser_y: f64[],
        orb_x: f64[],
        orb_y: f64[],
        orb_phase: f64[],
        orb_kind: i64[],
        // Rounds carried by each ammo drop, rolled when it spawns.
        orb_amount: i64[],
        // Coin drops are their own pickup stream so they can use a gold icon.
        coin_on: bool[],
        coin_x: f64[],
        coin_y: f64[],
        coin_amount: i64[],
        enemy_x: f64[],
        enemy_y: f64[],
        enemy_health: i64[],
        enemy_max: i64[],
        enemy_kind: i64[],
        enemy_flash: f64[],
        enemy_stun: f64[],
        enemy_fire: f64[],
        enemy_alive: bool[],
        // Seconds left in the electrified state, and whether this enemy has
        // already sent its jump during the current charge.
        enemy_charge: f64[],
        enemy_shock_jumped: bool[],
        // Beam caster: charge before the ray, then the live ray at a fixed line.
        enemy_beam_charge: f64[],
        enemy_beam_life: f64[],
        enemy_beam_y: f64[],
        // Mage blink destination, so the arena can telegraph the arrival point.
        enemy_warp_x: f64[],
        enemy_warp_y: f64[],
        enemy_warp_timer: f64[],
        enemy_push_x: f64[],
        enemy_push_y: f64[],
        enemy_push_from_x: f64[],
        enemy_push_from_y: f64[],
        enemy_push_life: f64[],
        // Spawner brood: these kills grant no XP and drop no ammo or hearts.
        enemy_minion: bool[],
        bullet_x: f64[],
        bullet_y: f64[],
        bullet_vx: f64[],
        bullet_vy: f64[],
        bullet_life: f64[],
        bullet_weapon: i64[],
        bullet_damage: i64[],
        // Bitmask of enemies this piercing bullet already passed through.
        bullet_hit: i64[],
        eb_x: f64[],
        eb_y: f64[],
        eb_vx: f64[],
        eb_vy: f64[],
        eb_life: f64[],
        eb_bounce: i64[],
        meteor_x: f64[],
        meteor_y: f64[],
        meteor_timer: f64[],
        meteor_active: bool[],
        wall_x: f64[],
        wall_y: f64[],
        wall_life: f64[],
        wall_health: i64[],
        wall_orbit: f64[],
        particle_x: f64[],
        particle_y: f64[],
        particle_vx: f64[],
        particle_vy: f64[],
        particle_life: f64[],
        particle_tint: u32[],
        star_x: f64[],
        star_y: f64[],
        star_phase: f64[],
        orb_life: f64[],
        mag: i64[],
        mag_size: i64[],
        // Rounds carried outside the magazine for the two limited guns.
        reserve: i64[],
        reload_timer: f64,
        reload_slot: i64,
        map_room: i64[],
        map_seen: bool[],
        map_cleared: bool[],
        map_looted: bool[],
        // True once the chest room's starting ammo drops were spawned.
        map_chest_ammo: bool[],
        room_x: i64,
        room_y: i64,
        room_depth: i64,
        door_cooldown: f64,
        // 0 closed to 1 open, animated only while the room has no enemies.
        door_open: f64,
        map_seed: u64,
        max_lives: i64,
        damage_bonus: i64,
        bullet_size_bonus: i64,
        bullet_speed_bonus: f64,
        // Extra pixels of travel before a round expires.
        range_bonus: f64,
        // Loop Cannon: rounds that leave one edge re-enter on the opposite one.
        wrap_bullets: bool,
        move_bonus: f64,
        // Extra seconds of invulnerability after a hit, raised by cards.
        invuln_bonus: f64,
        sonar_reduction: f64,
        double_shot: bool,
        homing: bool,
        // Extra enemies a bullet may pass through after the first hit.
        pierce_bonus: i64,
        // Magnet Coil: pulls ammo drops and hearts toward the player.
        magnet: bool,
        // Arc Coil: slot 0 fires chain lightning.
        shock_weapon: bool,
        // Seconds left on the "not enough heavy ammo" card message.
        card_notice: f64,
        // Rerolls left for the current chest offer.
        card_rerolls: i64,
        card_active: bool,
        // True once the current level-up offer was rolled, so an open overlay
        // always reports a ready set of three cards.
        card_offer_ready: bool,
        // Focused card for keyboard selection, and the focused pause button.
        card_focus: i64,
        pause_focus: i64,
        // Audio levels, 0..100, kept between runs. Muting keeps the level so the
        // slider position survives toggling the speaker button.
        music_volume: i64,
        sfx_volume: i64,
        music_muted: bool,
        sfx_muted: bool,
        // Cards collected on this run, oldest first. Only the latest 12 are kept.
        owned_cards: i64[],
        owned_count: i64,
        // Run progression: XP toward the next level and unclaimed level-ups.
        xp: i64,
        xp_next: i64,
        level: i64,
        pending_levels: i64,
        // True while the card overlay is a level reward (no rerolls, no closing).
        card_level_up: bool,
        // Short post-pick banner: seconds left and which card was chosen.
        card_fx: f64,
        card_fx_card: i64,
        // True while the shop overlay is up, so the world behind it stays frozen.
        shop_active: bool,
        // Held fire stays ignored until released after a menu or overlay closes
        // so the click that pressed CONTINUE, BACK or a card never shoots.
        fire_hold: bool,
        // True for the frame the shop opens, so the opening key or click does not
        // also buy the item underneath it.
        shop_ready: bool,
        shop_focus: i64,
        shop_sold: bool[],
        shop_notice: f64,
        shop_card: i64[],
        shop_talk: i64,
        // False while the player is aiming with the arrow keys; any mouse motion
        // brings the reticle back.
        mouse_aim: bool,
        // Last aim direction, so the hands and gun follow mouse or arrow aim.
        aim_dx: f64,
        aim_dy: f64,
        card_choice: i64[],
        chest_open: bool,
        chest_x: f64,
        chest_y: f64,
        reset_hold: f64,
        // Set while the card codex was opened from the pause screen, so coming
        // back resumes the current run instead of starting a fresh one.
        resume_codex: bool,
        // Ammo and hearts left behind in each room, so they survive a door.
        room_orb_x: f64[],
        room_orb_y: f64[],
        room_orb_kind: i64[],
        room_orb_amount: i64[],
        room_orb_on: bool[],
        // Coins left on each room's floor, so a door does not erase them.
        room_coin_on: bool[],
        room_coin_x: f64[],
        room_coin_y: f64[],
        room_coin_amount: i64[],
        room_heart_on: bool[],
        room_heart_x: f64[],
        room_heart_y: f64[],
        // Side the player entered from, so the boss can hold the far side.
        entry_dx: i64,
        entry_dy: i64,
        // Persistent progress counters loaded/saved through progress.p.
        runs: i64,
        wins: i64,
        // Music editor state: selected track, layer, section and preview.
        editor_track: i64,
        editor_layer: i64,
        editor_section: i64,
        editor_playing: bool,
        editor_col: i64,
        editor_row: i64,
        editor_play_start: f64,
        editor_play_token: i64,
        editor_sel_on: bool,
        editor_sel_dragging: bool,
        editor_sel_col0: i64,
        editor_sel_row0: i64,
        editor_sel_col1: i64,
        editor_sel_row1: i64,
        editor_solo_active: bool,
        editor_solo_channel: i64,
        editor_saved_enabled_mask: i64,
        editor_last_channel: i64,
        editor_last_channel_time: f64,
        editor_scroll: i64,
        editor_scroll_drag: bool,
        editor_repeat_code: i64,
        editor_repeat_at: f64,
        editor_sel_cells: bool[],
        editor_save_requested: bool,
        editor_save_flash: f64,
        resume_pending: bool,
        editor_hist: i64[],
        editor_hist_count: i64,
        editor_hist_pos: i64,
        editor_clip_on: bool,
        editor_clip_drum: bool,
        editor_clip_w: i64,
        editor_clip_h: i64,
        editor_clip_code: i64[],
        editor_clip_len: i64[],
        editor_clip_fx: i64[],
        editor_clip_wave: i64[],
        editor_grid_focus: bool,
        editor_help: bool,
        room_transition: f64,
        transition_dx: i64,
        transition_dy: i64,
        codex_scroll: f64,
        codex_drag: bool,
    },
}

// Reserve and zero every fixed-size buffer so the game loop never
// allocates. Called once, right after the World literal is created.
// A hit always grants at least the base window, plus any card bonus.
pub fn invulnerable_time(w: &World) -> f64 {
    INVULNERABLE_TIME + w.invuln_bonus
}

pub fn init_world(w: &mut World) {
    var history_index: i64 = 0;
    while history_index < 12 * 12800 {
        w.editor_hist.push(0);
        history_index += 1;
    }
    var sel_index: i64 = 0;
    while sel_index < 16 * 109 {
        w.editor_sel_cells.push(false);
        sel_index += 1;
    }
    var clip_index: i64 = 0;
    while clip_index < 16 * 109 {
        w.editor_clip_code.push(0);
        w.editor_clip_len.push(1);
        w.editor_clip_fx.push(0);
        w.editor_clip_wave.push(0);
        clip_index += 1;
    }

    var ammo_index: i64 = 0;
    while ammo_index < 3 {
        w.mag.push(0);
        w.mag_size.push(base_magazine(ammo_index));
        w.reserve.push(0);
        w.card_choice.push(0);
        ammo_index += 1;
    }

    // The album strip under the minimap holds 3 rows of 4 cards.
    var owned_index: i64 = 0;
    while owned_index < 12 {
        w.owned_cards.push(0);
        owned_index += 1;
    }

    var map_index: i64 = 0;
    while map_index < 25 {
        w.map_room.push(0);
        w.map_seen.push(false);
        w.map_cleared.push(false);
        w.map_looted.push(false);
        w.map_chest_ammo.push(false);
        map_index += 1;
    }

    // Drops and hearts remembered per room.
    var room_orb_index: i64 = 0;
    while room_orb_index < MAP_SIZE * MAP_SIZE * ORB_COUNT {
        w.room_orb_x.push(0.0);
        w.room_orb_y.push(0.0);
        w.room_orb_kind.push(0);
        w.room_orb_amount.push(0);
        w.room_orb_on.push(false);
        w.room_coin_on.push(false);
        w.room_coin_x.push(0.0);
        w.room_coin_y.push(0.0);
        w.room_coin_amount.push(0);
        room_orb_index += 1;
    }
    var room_heart_index: i64 = 0;
    while room_heart_index < MAP_SIZE * MAP_SIZE {
        w.room_heart_on.push(false);
        w.room_heart_x.push(0.0);
        w.room_heart_y.push(0.0);
        room_heart_index += 1;
    }

    // Ammo drops dropped by enemies.
    var orb_index: i64 = 0;
    while orb_index < ORB_COUNT {
        w.orb_x.push(0.0);
        w.orb_y.push(0.0);
        w.orb_phase.push(0.0);
        w.orb_kind.push(0);
        w.orb_amount.push(0);
        w.orb_life.push(0.0);
        w.coin_on.push(false);
        w.coin_x.push(0.0);
        w.coin_y.push(0.0);
        w.coin_amount.push(0);
        orb_index += 1;
    }

    var shop_index: i64 = 0;
    while shop_index < SHOP_WARES {
        w.shop_sold.push(false);
        shop_index += 1;
    }
    var card_ware: i64 = 0;
    while card_ware < 3 {
        w.shop_card.push(0);
        card_ware += 1;
    }

    // Enemies.
    var enemy_index: i64 = 0;
    while enemy_index < ENEMY_COUNT {
        w.enemy_x.push(0.0);
        w.enemy_y.push(0.0);
        w.enemy_health.push(0);
        w.enemy_max.push(1);
        w.enemy_kind.push(KIND_SHOOTER);
        w.enemy_flash.push(0.0);
        w.enemy_stun.push(0.0);
        w.enemy_fire.push(0.0);
        w.enemy_alive.push(false);
        w.enemy_charge.push(0.0);
        w.enemy_shock_jumped.push(false);
        w.enemy_beam_charge.push(0.0);
        w.enemy_beam_life.push(0.0);
        w.enemy_beam_y.push(0.0);
        w.enemy_warp_x.push(0.0);
        w.enemy_warp_y.push(0.0);
        w.enemy_warp_timer.push(0.0);
        w.enemy_push_x.push(0.0);
        w.enemy_push_y.push(0.0);
        w.enemy_push_from_x.push(0.0);
        w.enemy_push_from_y.push(0.0);
        w.enemy_push_life.push(0.0);
        w.enemy_minion.push(false);
        enemy_index += 1;
    }

    var laser_index: i64 = 0;
    while laser_index < LASER_COUNT {
        w.laser_phase.push(0);
        w.laser_timer.push(0.0);
        w.laser_y.push(260.0);
        laser_index += 1;
    }

    // Player bullets.
    var bullet_index: i64 = 0;
    while bullet_index < BULLET_COUNT {
        w.bullet_x.push(0.0);
        w.bullet_y.push(0.0);
        w.bullet_vx.push(0.0);
        w.bullet_vy.push(0.0);
        w.bullet_life.push(0.0);
        w.bullet_weapon.push(0);
        w.bullet_damage.push(0);
        w.bullet_hit.push(0);
        bullet_index += 1;
    }

    // Enemy bullets.
    var eb_index: i64 = 0;
    while eb_index < EBULLET_COUNT {
        w.eb_x.push(0.0);
        w.eb_y.push(0.0);
        w.eb_vx.push(0.0);
        w.eb_vy.push(0.0);
        w.eb_life.push(0.0);
        w.eb_bounce.push(0);
        eb_index += 1;
    }

    // Boss traps.
    var meteor_index: i64 = 0;
    while meteor_index < METEOR_COUNT {
        w.meteor_x.push(0.0);
        w.meteor_y.push(0.0);
        w.meteor_timer.push(0.0);
        w.meteor_active.push(false);
        meteor_index += 1;
    }
    var wall_index: i64 = 0;
    while wall_index < WALL_COUNT {
        w.wall_x.push(0.0);
        w.wall_y.push(0.0);
        w.wall_life.push(0.0);
        w.wall_health.push(0);
        w.wall_orbit.push(0.0);
        wall_index += 1;
    }

    // Particles.
    var particle_index: i64 = 0;
    while particle_index < PARTICLE_COUNT {
        w.particle_x.push(0.0);
        w.particle_y.push(0.0);
        w.particle_vx.push(0.0);
        w.particle_vy.push(0.0);
        w.particle_life.push(0.0);
        w.particle_tint.push(0);
        particle_index += 1;
    }

    // Stars.
    var star_index: i64 = 0;
    while star_index < STAR_COUNT {
        w.star_x.push(rand_float(&mut w.rng, WIDTH) as f64);
        w.star_y.push(rand_float(&mut w.rng, HEIGHT) as f64);
        w.star_phase.push(rand_float(&mut w.rng, 628) / 100.0);
        star_index += 1;
    }
}

pub type WeaponStats {
    pub { damage: i64, cooldown: f64, speed: f64, radius: i64, range: f64, color: u32 },
}

pub type OrbStats {
    pub { radius: i64, color: u32, ammo_kind: i64 },
}

pub fn weapon_stats(slot: i64) -> WeaponStats {
    let stats: WeaponStats = match slot {
        0 => WeaponStats { damage: 3,
            cooldown: 0.09,
            speed: 610.0,
            radius: 2,
            range: 470.0,
            color: rgb(110, 215, 255) },
        1 => WeaponStats { damage: 9,
            cooldown: 0.17,
            speed: 560.0,
            radius: 3,
            range: 560.0,
            color: rgb(255, 210, 90) },
        _ => WeaponStats { damage: 15,
            cooldown: 0.42,
            speed: 450.0,
            radius: 5,
            range: 400.0,
            color: rgb(255, 110, 100) },
    };
    stats
}

pub fn orb_stats(kind: i64) -> OrbStats {
    let stats: OrbStats = match kind {
        0 => OrbStats { radius: 18, color: rgb(70, 150, 255), ammo_kind: 0 },
        1 => OrbStats { radius: 13, color: rgb(255, 210, 90), ammo_kind: 1 },
        _ => OrbStats { radius: 9, color: rgb(255, 80, 90), ammo_kind: 2 },
    };
    stats
}

pub fn random_orb_kind(state: &mut u64) -> i64 {
    let roll: i64 = random::next_range(state, 100);
    match roll {
        0..=54 => 0,
        55..=84 => 1,
        _ => 2,
    }
}

pub fn wave_count(wave: i64) -> i64 {
    if wave >= BOSS_WAVE { 1 } else { 2 + wave * 2 / 3 }
}

// Each wave tier mixes a different pool; some kinds only show up later and
// the spawn pass can swap an occasional slot for the harasser.
pub fn wave_enemy_kind(wave: i64, index: i64) -> i64 {
    let roll: i64 = (index * 7 + wave * 5) % 10;
    if wave >= BOSS_WAVE {
        ret KIND_BOSS
    }
    if wave <= 1 {
        ret KIND_SHOOTER
    }
    if wave <= 3 {
        ret match roll {
            0..=2 => KIND_CHARGER,
            3..=4 => KIND_PACK,
            5..=6 if wave == 3 => KIND_CROSS,
            _ => KIND_SHOOTER,
        };
    }
    if wave <= 5 {
        ret match roll {
            0..=1 => KIND_CROSS,
            2..=3 => KIND_SNIPER,
            4..=5 => KIND_SPLITTER,
            6..=7 => KIND_CHARGER,
            _ => KIND_SHOOTER,
        };
    }
    if wave <= 7 {
        ret match roll {
            0..=1 => KIND_SPAWNER,
            2..=3 => KIND_BEAM,
            4..=5 => KIND_MAGE,
            6..=7 => KIND_SNIPER,
            _ => KIND_CROSS,
        };
    }
    ret match roll {
        0..=1 => KIND_MAGE,
        2..=3 => KIND_BEAM,
        4..=5 => KIND_SPAWNER,
        6..=7 => KIND_WISP,
        _ => KIND_SNIPER,
    };
}

pub fn enemy_health_for(kind: i64, wave: i64) -> i64 {
    let health: i64 = match kind {
        3 => 540,
        2 => 5 + wave,
        1 => 26 + wave * 4,
        6 => 44 + wave * 5,
        9 => 30 + wave * 4,
        10 => 34 + wave * 5,
        5 => 26 + wave * 4,
        7 => 18 + wave * 3,
        8 => 6 + wave * 2,
        4 => 16 + wave * 3,
        11 => 10 + wave * 2,
        _ => 14 + wave * 3,
    };
    health
}

pub fn enemy_radius_for(kind: i64) -> i64 {
    let radius: i64 = match kind {
        3 => 25,
        2 => 11,
        1 => 17,
        6 => 20,
        9 => 14,
        10 => 15,
        5 => 15,
        7 => 12,
        8 => 8,
        4 => 14,
        11 => 9,
        _ => 15,
    };
    radius
}

// Distance an enemy keeps from the player, so it never crowds the arena.
// Rushers use 0 so they always close in; the sniper and summoner hang back.
pub fn enemy_keep_away(kind: i64) -> f64 {
    let distance: f64 = match kind {
        3 => 140.0,
        2 => 70.0,
        1 => 105.0,
        4 => 0.0,
        5 => 160.0,
        6 => 220.0,
        7 => 260.0,
        8 => 0.0,
        9 => 180.0,
        10 => 170.0,
        11 => 90.0,
        _ => 150.0,
    };
    distance
}

pub fn enemy_speed_scale(kind: i64) -> f64 {
    let scale: f64 = match kind {
        3 => 0.6,
        2 => 1.9,
        1 => 0.8,
        4 => 2.2,
        5 => 1.0,
        6 => 0.45,
        7 => 0.7,
        8 => 1.6,
        9 => 0.8,
        10 => 0.9,
        11 => 1.9,
        _ => 1.0,
    };
    scale
}

pub fn rand_float(state: &mut u64, bound: i64) -> f64 {
    random::next_range(state, bound) as f64
}

pub fn clear_spot(orb_x: &f64[], orb_y: &f64[], skip: i64, x: f64, y: f64) -> bool {
    var index: i64 = 0;
    while index < len(*orb_x) {
        let {dx: f64 = (*orb_x)[index] - x, dy: f64 = (*orb_y)[index] - y};
        if index != skip && dx * dx + dy * dy < ORB_MIN_GAP * ORB_MIN_GAP {
            ret false
        }
        index += 1;
    }
    true
}

pub fn place_orb(world: &mut World, skip: i64) -> (f64, f64) {
    var {
        x: f64 = 70.0 + rand_float(&mut world.rng, WIDTH - 140),
        y: f64 = 90.0 + rand_float(&mut world.rng, HEIGHT - 170),
        attempts: i64 = 0
    };
    while attempts < 24 {
        if clear_spot(&world.orb_x, &world.orb_y, skip, x, y) {
            ret x, y
        }
        x = 70.0 + rand_float(&mut world.rng, WIDTH - 140);
        y = 90.0 + rand_float(&mut world.rng, HEIGHT - 170);
        attempts += 1;
    }
    x, y
}

pub fn free_slot(life: &f64[]) -> i64 {
    var index: i64 = 0;
    while index < len(*life) {
        let slot_life: f64 = (*life)[index];
        if slot_life <= 0.0 {
            ret index
        }
        index += 1;
    } - 1
}

pub fn free_enemy_slot(alive: &bool[]) -> i64 {
    var index: i64 = 0;
    while index < len(*alive) {
        let slot_alive: bool = (*alive)[index];
        if !slot_alive {
            ret index
        }
        index += 1;
    } - 1
}

pub fn respawn_orbs(world: &mut World) {
    var index: i64 = 0;
    while index < len(world.orb_x) {
        let new_x, new_y = place_orb(world, index);
        world.orb_x[index] = new_x;
        world.orb_y[index] = new_y;
        world.orb_phase[index] = rand_float(&mut world.rng, 628) / 100.0;
        let kind: i64 = random_orb_kind(&mut world.rng);
        world.orb_kind[index] = kind;
        world.orb_amount[index] = if kind == 2 { 1 + random::next_range(&mut world.rng, 3) } else { 1 + random::next_range(&mut world.rng, 6) };
        index += 1;
    }
}

pub fn base_magazine(slot: i64) -> i64 {
    match slot {
        0 => 9,
        1 => 6,
        _ => 3,
    }
}

// The starting gun reloads from an endless supply; the other two draw from a
// magazine and a finite reserve.
pub fn ammo_is_infinite(slot: i64) -> bool {
    slot == 0
}

// A generous ceiling keeps the HUD to three digits without ever wasting a
// realistic amount of collected ammo.
pub const AMMO_RESERVE_MAX: i64 = 999;

pub fn gun_stats(world: &World, slot: i64) -> WeaponStats {
    var stats: WeaponStats = weapon_stats(slot);
    stats.damage += world.damage_bonus;
    stats.radius += world.bullet_size_bonus;
    stats.speed *= 1.0 + world.bullet_speed_bonus;
    stats.range += world.range_bonus;
    stats
}

pub fn sonar_cooldown_for(world: &World) -> f64 {
    var seconds: f64 = SONAR_COOLDOWN * (1.0 - world.sonar_reduction);
    if seconds < 2.0 {
        seconds = 2.0
    }
    seconds
}

pub fn start_reload(world: &mut World) -> bool {
    if world.reload_timer > 0.0 {
        ret false
    }
    let slot: i64 = world.weapon;
    if world.mag[slot] >= world.mag_size[slot] {
        ret false
    }
    // The light gun always has ammo; the others need rounds in reserve.
    if !(ammo_is_infinite(slot)) && world.reserve[slot] <= 0 {
        ret false
    }
    world.reload_slot = slot;
    world.reload_timer = RELOAD_TIME;
    true
}

pub fn complete_reload(world: &mut World) {
    let slot: i64 = world.reload_slot;
    if ammo_is_infinite(slot) {
        world.mag[slot] = world.mag_size[slot];
        ret;
    }
    let need: i64 = world.mag_size[slot] - world.mag[slot];
    var take: i64 = world.reserve[slot];
    if take > need {
        take = need
    }
    world.mag[slot] += take;
    world.reserve[slot] -= take;
}

// Drops fill the magazine first; anything that does not fit is kept in the
// reserve, so a pickup is never wasted on a full magazine. Written as a flat
// if/else on the World fields: the older local-variable version was silently
// dropped by the release optimizer, which lost every medium and heavy pickup.
pub fn collect_ammo(world: &mut World, index: i64) {
    let slot: i64 = world.orb_kind[index];
    if slot <= 0 {
        ret
    }
    let amount: i64 = world.orb_amount[index];
    if amount <= 0 {
        ret
    }
    let space: i64 = world.mag_size[slot] - world.mag[slot];
    if space <= 0 {
        world.reserve[slot] += amount
    } else if space >= amount {
        world.mag[slot] += amount
    } else {
        world.reserve[slot] = world.reserve[slot] + amount - space;
        world.mag[slot] = world.mag_size[slot];
    }
    if world.reserve[slot] > AMMO_RESERVE_MAX {
        world.reserve[slot] = AMMO_RESERVE_MAX
    }
}

// Five qualities, from the modest common upgrades to the mythic weapon.
pub fn card_rarity(card: i64) -> i64 {
    // Hand-placed outliers: the double-shot is a headline legendary, while
    // Loop Cannon sits one tier below it as an epic utility pick.
    ret match card {
        8 => RARITY_LEGENDARY,
        15 => RARITY_EPIC,
        0..=3 => RARITY_COMMON,
        4..=7 => RARITY_RARE,
        9..=10 => RARITY_EPIC,
        11..=13 => RARITY_LEGENDARY,
        14 => RARITY_MYTHIC,
        _ => RARITY_LEGENDARY,
    };
}

// Weapons change how the guns feel; traits change the runner instead.
pub fn card_is_weapon(card: i64) -> bool {
    ret match card {
        1 | 3 | 6 | 7 | 8 | 11 | 13 | 14 | 15 => true,
        _ => false,
    };
}

// What a card costs: 0 free, 1 medium ammo, 2 heavy ammo, 3 life.
pub fn card_cost_kind(card: i64) -> i64 {
    ret match card {
        8 | 9 | 10 => 1,
        11 | 12 | 13 | 15 => 2,
        14 => 3,
        _ => 0,
    };
}

// Prices fit inside one magazine, since that is all the ammo a weapon has.
pub fn card_cost_amount(card: i64) -> i64 {
    ret match card {
        8 => 4,
        9 => 3,
        10 => 2,
        11 => 2,
        12 => 1,
        13 => 2,
        15 => 2,
        _ => MYTHIC_LIFE_COST,
    };
}

pub fn apply_card(world: &mut World, card: i64) {
    match card {
        0 => {
            world.mag_size[0] += 4;
        },
        1 => {
            world.bullet_size_bonus += 2;
        },
        2 => {
            world.move_bonus += 35.0;
        },
        3 => {
            // Scrap Cannon: a common weapon that hits hard but flies slower.
            world.damage_bonus += 4;
            world.bullet_speed_bonus -= 0.2;
            if world.bullet_speed_bonus < -0.35 {
                world.bullet_speed_bonus = -0.35
            }
        },
        4 => {
            world.mag_size[1] += 2;
        },
        5 => {
            world.max_lives += 1;
            world.lives += 1;
        },
        6 => {
            world.damage_bonus += 2;
        },
        7 => {
            world.bullet_speed_bonus += 0.3;
            world.bullet_size_bonus += 1;
        },
        8 => {
            world.double_shot = true;
        },
        9 => {
            world.magnet = true;
        },
        10 => {
            world.sonar_reduction += 0.3;
            if world.sonar_reduction > 0.6 {
                world.sonar_reduction = 0.6
            }
        },
        11 => {
            world.homing = true;
        },
        12 => {
            world.invuln_bonus += 0.4;
            if world.invuln_bonus > 1.8 {
                world.invuln_bonus = 1.8
            }
        },
        13 => {
            // Arc Coil: the primary weapon now fires chain lightning.
            world.shock_weapon = true;
        },
        14 => {
            // Singularity Lance: a heavy weapon upgrade that pierces, homes and
            // detonates on every enemy it crosses.
            world.damage_bonus += 6;
            world.bullet_size_bonus += 2;
            world.bullet_speed_bonus += 0.25;
            world.pierce_bonus += 2;
            world.homing = true;
        },
        15 => {
            // Loop Cannon: rounds fly farther and wrap around the arena edges.
            world.range_bonus += 150.0;
            if world.range_bonus > 450.0 {
                world.range_bonus = 450.0
            }
            world.wrap_bullets = true;
        },
        _ => {},
    }
}

fn owned_has(world: &World, card: i64) -> bool {
    var index: i64 = 0;
    while index < world.owned_count {
        if world.owned_cards[index] == card {
            ret true
        }
        index += 1;
    }
    false
}

// Reverse one card's stat changes when it is sold. Trait flags are only
// cleared when no other owned card still supplies that trait.
pub fn remove_card(world: &mut World, card: i64) {
    match card {
        0 => {
            world.mag_size[0] -= 4;
            if world.mag_size[0] < base_magazine(0) {
                world.mag_size[0] = base_magazine(0)
            }
        },
        1 => {
            world.bullet_size_bonus -= 2;
            if world.bullet_size_bonus < 0 {
                world.bullet_size_bonus = 0
            }
        },
        2 => {
            world.move_bonus -= 35.0;
            if world.move_bonus < 0.0 {
                world.move_bonus = 0.0
            }
        },
        3 => {
            world.damage_bonus -= 4;
            if world.damage_bonus < 0 {
                world.damage_bonus = 0
            }
            world.bullet_speed_bonus += 0.2;
        },
        4 => {
            world.mag_size[1] -= 2;
            if world.mag_size[1] < base_magazine(1) {
                world.mag_size[1] = base_magazine(1)
            }
        },
        5 => {
            world.max_lives -= 1;
            if world.max_lives < PLAYER_LIVES {
                world.max_lives = PLAYER_LIVES
            }
            if world.lives > world.max_lives {
                world.lives = world.max_lives
            }
        },
        6 => {
            world.damage_bonus -= 2;
            if world.damage_bonus < 0 {
                world.damage_bonus = 0
            }
        },
        7 => {
            world.bullet_speed_bonus -= 0.3;
            world.bullet_size_bonus -= 1;
            if world.bullet_size_bonus < 0 {
                world.bullet_size_bonus = 0
            }
        },
        8 => {
            if !(owned_has(world, 8)) {
                world.double_shot = false
            }
        },
        9 => {
            if !(owned_has(world, 9)) {
                world.magnet = false
            }
        },
        10 => {
            world.sonar_reduction -= 0.3;
            if world.sonar_reduction < 0.0 {
                world.sonar_reduction = 0.0
            }
        },
        11 => {
            if !(owned_has(world, 11)) && !(owned_has(world, 14)) {
                world.homing = false
            }
        },
        12 => {
            world.invuln_bonus -= 0.4;
            if world.invuln_bonus < 0.0 {
                world.invuln_bonus = 0.0
            }
        },
        13 => {
            world.shock_weapon = false;
        },
        14 => {
            world.damage_bonus -= 6;
            if world.damage_bonus < 0 {
                world.damage_bonus = 0
            }
            world.bullet_size_bonus -= 2;
            if world.bullet_size_bonus < 0 {
                world.bullet_size_bonus = 0
            }
            world.bullet_speed_bonus -= 0.25;
            world.pierce_bonus -= 2;
            if world.pierce_bonus < 0 {
                world.pierce_bonus = 0
            }
            if !(owned_has(world, 14)) && !(owned_has(world, 11)) {
                world.homing = false
            }
        },
        15 => {
            world.range_bonus -= 150.0;
            if world.range_bonus < 0.0 {
                world.range_bonus = 0.0
            }
            if !(owned_has(world, 15)) {
                world.wrap_bullets = false
            }
        },
        _ => {},
    }
}

// --- Shop -----------------------------------------------------------------
// Wares 0..2 are the counter's gear; 3..5 are its three cards. A card's price
// follows its rarity, and selling one back pays a fraction of that price.
pub fn card_buy_price(card: i64) -> i64 {
    let rarity: i64 = card_rarity(card);
    match rarity {
        RARITY_COMMON => 6,
        RARITY_RARE => 10,
        RARITY_EPIC => 18,
        RARITY_LEGENDARY => 28,
        _ => 45,
    }
}

pub fn card_sell_price(card: i64) -> i64 {
    let price: i64 = card_buy_price(card) * 2 / 5;
    if price < 1 {
        ret 1
    }
    price
}

pub fn ware_price(w: &World, ware: i64) -> i64 {
    match ware {
        0 => 8,
        1 => 5,
        2 => 9,
        _ if ware >= 3 && ware < SHOP_WARES => card_buy_price(w.shop_card[ware - 3]),
        _ => 0,
    }
}

// The counter hugs a wall without a door, so the shopkeeper always stands
// behind it facing the room: 0 top, 1 bottom, 2 left, 3 right.
pub fn shop_wall(w: &World) -> i64 {
    if !(room_has_door(w, 0, -1)) {
        ret 0
    }
    if !(room_has_door(w, 0, 1)) {
        ret 1
    }
    if !(room_has_door(w, -1, 0)) {
        ret 2
    }
    if !(room_has_door(w, 1, 0)) {
        ret 3
    }
    0
}

// Full-span counter: horizontal against the top or bottom wall, vertical
// against the left or right wall, flush with the inner wall faces.
pub fn shop_table_rect(w: &World) -> (f64, f64, f64, f64) {
    let {
        wall: i64 = shop_wall(w),
        half: f64 = SHOP_COUNTER_THICK / 2.0,
        span_w: f64 = (WIDTH - ROOM_WALL * 2) as f64,
        span_h: f64 = (HEIGHT - ROOM_WALL * 2) as f64
    };
    match wall {
        1 => {
            ret ROOM_WALL as f64,
            (HEIGHT as f64 - SHOP_COUNTER_CENTER - half),
            span_w,
            SHOP_COUNTER_THICK;
        },
        2 => {
            ret SHOP_COUNTER_CENTER - half, ROOM_WALL as f64, SHOP_COUNTER_THICK, span_h;
        },
        3 => {
            ret WIDTH as f64 - SHOP_COUNTER_CENTER - half,
            ROOM_WALL as f64,
            SHOP_COUNTER_THICK,
            span_h;
        },
        _ => {},
    }
    ROOM_WALL as f64, SHOP_COUNTER_CENTER - half, span_w, SHOP_COUNTER_THICK
}

pub fn shop_counter_pos(w: &World) -> (f64, f64) {
    let rx, ry, rw, rh = shop_table_rect(w);
    rx + rw / 2.0, ry + rh / 2.0
}

pub fn near_shop(w: &World) -> bool {
    let pos_x, pos_y = shop_counter_pos(w);
    let {dx: f64 = w.player_x - pos_x, dy: f64 = w.player_y - pos_y};
    dx * dx + dy * dy < SHOP_REACH * SHOP_REACH
}

pub fn room_at(world: &World, x: i64, y: i64) -> i64 {
    if x < 0 || x >= MAP_SIZE || y < 0 || y >= MAP_SIZE {
        ret ROOM_NONE
    }
    world.map_room[y * MAP_SIZE + x]
}

pub fn room_has_door(world: &World, dx: i64, dy: i64) -> bool {
    room_at(world, world.room_x + dx, world.room_y + dy) != ROOM_NONE
}

pub fn clear_drops(world: &mut World) {
    var index: i64 = 0;
    while index < ORB_COUNT {
        world.orb_life[index] = 0.0;
        index += 1;
    }
}

// Copy the live drops and heart of the current room into that room's slots.
pub fn stash_room_items(world: &mut World) {
    let room: i64 = world.room_y * MAP_SIZE + world.room_x;
    var slot: i64 = 0;
    while slot < ORB_COUNT {
        let store: i64 = room * ORB_COUNT + slot;
        if world.orb_life[slot] > 0.0 {
            world.room_orb_on[store] = true;
            world.room_orb_x[store] = world.orb_x[slot];
            world.room_orb_y[store] = world.orb_y[slot];
            world.room_orb_kind[store] = world.orb_kind[slot];
            world.room_orb_amount[store] = world.orb_amount[slot];
        } else {
            world.room_orb_on[store] = false
        }
        if world.coin_on[slot] {
            world.room_coin_on[store] = true;
            world.room_coin_x[store] = world.coin_x[slot];
            world.room_coin_y[store] = world.coin_y[slot];
            world.room_coin_amount[store] = world.coin_amount[slot];
        } else {
            world.room_coin_on[store] = false
        }
        slot += 1;
    }
    world.room_heart_on[room] = world.heart_active;
    world.room_heart_x[room] = world.heart_x;
    world.room_heart_y[room] = world.heart_y;
}

// Bring the stored drops and heart of the current room back into play.
pub fn restore_room_items(world: &mut World) {
    let room: i64 = world.room_y * MAP_SIZE + world.room_x;
    var slot: i64 = 0;
    while slot < ORB_COUNT {
        let store: i64 = room * ORB_COUNT + slot;
        if world.room_orb_on[store] {
            world.orb_x[slot] = world.room_orb_x[store];
            world.orb_y[slot] = world.room_orb_y[store];
            world.orb_kind[slot] = world.room_orb_kind[store];
            world.orb_amount[slot] = world.room_orb_amount[store];
            world.orb_phase[slot] = slot as f64 * 0.7;
            world.orb_life[slot] = 16.0;
        } else {
            world.orb_life[slot] = 0.0
        }
        if world.room_coin_on[store] {
            world.coin_on[slot] = true;
            world.coin_x[slot] = world.room_coin_x[store];
            world.coin_y[slot] = world.room_coin_y[store];
            world.coin_amount[slot] = world.room_coin_amount[store];
        } else {
            world.coin_on[slot] = false
        }
        slot += 1;
    }
    world.heart_active = world.room_heart_on[room];
    world.heart_x = world.room_heart_x[room];
    world.heart_y = world.room_heart_y[room];
}

pub fn clear_room_items(world: &mut World) {
    var index: i64 = 0;
    while index < len(world.room_orb_on) {
        world.room_orb_on[index] = false;
        world.room_orb_x[index] = 0.0;
        world.room_orb_y[index] = 0.0;
        world.room_orb_kind[index] = 0;
        world.room_orb_amount[index] = 0;
        world.room_coin_on[index] = false;
        world.room_coin_x[index] = 0.0;
        world.room_coin_y[index] = 0.0;
        world.room_coin_amount[index] = 0;
        index += 1;
    }
    index = 0;
    while index < len(world.room_heart_on) {
        world.room_heart_on[index] = false;
        world.room_heart_x[index] = 0.0;
        world.room_heart_y[index] = 0.0;
        index += 1;
    }
}

// Coin value by how dangerous a kill is. Weak chaff and summoned brood pay
// nothing, so farming them is never worthwhile.
pub fn coin_base_for(kind: i64) -> i64 {
    match kind {
        KIND_PACK | KIND_SUICIDE | KIND_WISP => 0,
        KIND_CHARGER => 3,
        KIND_SPLITTER | KIND_CROSS | KIND_SNIPER => 4,
        KIND_BEAM => 5,
        KIND_MAGE => 6,
        KIND_SPAWNER => 8,
        KIND_BOSS => 40,
        _ => 2,
    }
}

// Every eligible kill drops coins; only the amount varies, rolled in a
// 50%..150% band around the enemy's base reward.
pub fn drop_coins(world: &mut World, enemy: i64) {
    if world.enemy_minion[enemy] {
        ret
    }
    let base: i64 = coin_base_for(world.enemy_kind[enemy]);
    if base <= 0 {
        ret
    }
    let roll: i64 = 50 + random::next_range(&mut world.rng, 101);
    var amount: i64 = base * roll / 100;
    if amount < 1 {
        amount = 1
    }
    var slot: i64 = 0;
    while slot < ORB_COUNT && world.coin_on[slot] {
        slot += 1;
    }
    if slot >= ORB_COUNT {
        // Never lose a reward just because the floor is crowded.
        world.coins += amount;
        ret;
    }
    world.coin_on[slot] = true;
    world.coin_x[slot] = world.enemy_x[enemy];
    world.coin_y[slot] = world.enemy_y[enemy];
    world.coin_amount[slot] = amount;
}

pub fn drop_ammo(world: &mut World, x: f64, y: f64, kind: i64) {
    // The light gun has an infinite reserve, so it never drops ammo.
    if kind <= 0 {
        ret
    }
    var slot: i64 = 0;
    while slot < ORB_COUNT && world.orb_life[slot] > 0.0 {
        slot += 1;
    }
    if slot >= ORB_COUNT {
        ret
    }
    world.orb_life[slot] = 16.0;
    world.orb_x[slot] = x;
    world.orb_y[slot] = y;
    world.orb_phase[slot] = rand_float(&mut world.rng, 628) / 100.0;
    world.orb_kind[slot] = kind;
    world.orb_amount[slot] = match kind {
        2 => 1 + random::next_range(&mut world.rng, 3),
        _ => 1 + random::next_range(&mut world.rng, 6),
    };
}

pub fn generate_map(world: &mut World) {
    clear_room_items(world);
    var clear_index: i64 = 0;
    while clear_index < MAP_SIZE * MAP_SIZE {
        world.map_room[clear_index] = ROOM_NONE;
        world.map_seen[clear_index] = false;
        world.map_cleared[clear_index] = false;
        world.map_looted[clear_index] = false;
        world.map_chest_ammo[clear_index] = false;
        clear_index += 1;
    }

    var {px: i64[10] = [0; 10], py: i64[10] = [0; 10], done: bool = false, attempt: i64 = 0};
    while attempt < 80 && !done {
        px[0] = 2;
        py[0] = 2;
        var {cx: i64 = 2, cy: i64 = 2, step: i64 = 1, stuck: bool = false};
        while step < 10 && !stuck {
            let first_dir: i64 = random::next_range(&mut world.rng, 4);
            var {chosen: i64 = -1, tries: i64 = 0};
            while tries < 4 && chosen < 0 {
                let dir: i64 = (first_dir + tries) % 4;
                var {nx: i64 = cx, ny: i64 = cy};
                match dir {
                    0 => {
                        ny -= 1;
                    },
                    1 => {
                        nx += 1;
                    },
                    2 => {
                        ny += 1;
                    },
                    _ => {
                        nx -= 1;
                    },
                }
                let in_bounds: bool = nx >= 0 && nx < MAP_SIZE && ny >= 0 && ny < MAP_SIZE;
                var used: bool = false;
                if in_bounds {
                    var check: i64 = 0;
                    while check < step {
                        used = used || px[check] == nx && py[check] == ny;
                        check += 1;
                    }
                }
                if in_bounds && !used {
                    chosen = dir
                }
                tries += 1;
            }
            if chosen >= 0 {
                match chosen {
                    0 => {
                        cy -= 1;
                    },
                    1 => {
                        cx += 1;
                    },
                    2 => {
                        cy += 1;
                    },
                    _ => {
                        cx -= 1;
                    },
                }
                px[step] = cx;
                py[step] = cy;
                step += 1;
            } else {
                stuck = true
            }
        }
        if !stuck && step == 10 {
            // The chest room sits close to the start, while the boss stays
            // far enough away that it cannot be the first door you open.
            let {
                chest_raw_x: i64 = px[3] - px[0],
                chest_raw_y: i64 = py[3] - py[0],
                boss_raw_x: i64 = px[9] - px[0],
                boss_raw_y: i64 = py[9] - py[0],
                chest_dx: i64 = if chest_raw_x < 0 { -chest_raw_x } else { chest_raw_x },
                chest_dy: i64 = if chest_raw_y < 0 { -chest_raw_y } else { chest_raw_y },
                boss_dx: i64 = if boss_raw_x < 0 { -boss_raw_x } else { boss_raw_x },
                boss_dy: i64 = if boss_raw_y < 0 { -boss_raw_y } else { boss_raw_y }
            };
            done = chest_dx + chest_dy <= 2 && boss_dx + boss_dy >= 3;
        }
        attempt += 1;
    }

    if !done {
        // Connected fallback for the rare walk that traps itself.
        px[0] = 2;
        py[0] = 2;
        px[1] = 2;
        py[1] = 1;
        px[2] = 1;
        py[2] = 1;
        px[3] = 1;
        py[3] = 2;
        px[4] = 0;
        py[4] = 2;
        px[5] = 0;
        py[5] = 3;
        px[6] = 0;
        py[6] = 4;
        px[7] = 1;
        py[7] = 4;
        px[8] = 2;
        py[8] = 4;
        px[9] = 3;
        py[9] = 4;
    }

    var mark: i64 = 0;
    while mark < 10 {
        world.map_room[py[mark] * MAP_SIZE + px[mark]] = ROOM_NORMAL;
        mark += 1;
    }
    world.map_room[py[0] * MAP_SIZE + px[0]] = ROOM_START;
    world.map_room[py[3] * MAP_SIZE + px[3]] = ROOM_ARTILLERY;
    world.map_room[py[6] * MAP_SIZE + px[6]] = ROOM_SHOP;
    world.map_room[py[9] * MAP_SIZE + px[9]] = ROOM_BOSS;
    world.room_x = px[0];
    world.room_y = py[0];
}

pub fn clear_hazards(world: &mut World) {
    var index: i64 = 0;
    while index < len(world.laser_phase) {
        world.laser_phase[index] = 0;
        world.laser_timer[index] = 0.0;
        index += 1;
    }
    index = 0;
    while index < len(world.bullet_life) {
        world.bullet_life[index] = 0.0;
        index += 1;
    }
    index = 0;
    while index < len(world.eb_life) {
        world.eb_life[index] = 0.0;
        index += 1;
    }
    index = 0;
    while index < len(world.enemy_beam_charge) {
        world.enemy_beam_charge[index] = 0.0;
        world.enemy_beam_life[index] = 0.0;
        index += 1;
    }
    index = 0;
    while index < len(world.meteor_active) {
        world.meteor_active[index] = false;
        index += 1;
    }
    index = 0;
    while index < len(world.wall_life) {
        world.wall_life[index] = 0.0;
        world.wall_health[index] = 0;
        index += 1;
    }
}

// Muzzle position of one hand, matching the player drawing. Hand 1 is the
// right-side gun hand and -1 is the left-side akimbo hand.
pub fn player_muzzle(w: &World, hand: i64) -> (f64, f64) {
    let {
        aim_raw: f64 = sqrt(w.aim_dx * w.aim_dx + w.aim_dy * w.aim_dy),
        aim_x: f64 = if aim_raw > 0.001 { w.aim_dx / aim_raw } else { 1.0 },
        aim_y: f64 = if aim_raw > 0.001 { w.aim_dy / aim_raw } else { 0.0 }
    };
    let {
        side_x: f64 = -aim_y * hand as f64,
        side_y: f64 = aim_x * hand as f64,
        barrel_len: f64 = if w.weapon == 2 { 23.0 } else if w.weapon == 1 { 28.0 } else { 19.0 }
    };
    let {
        hand_x: f64 = w.player_x + side_x * 13.0 + aim_x * 5.0,
        hand_y: f64 = w.player_y + side_y * 13.0 + aim_y * 5.0
    };
    hand_x + aim_x * barrel_len, hand_y + aim_y * barrel_len
}
